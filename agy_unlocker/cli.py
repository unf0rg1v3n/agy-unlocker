"""Командный интерфейс agy-unlocker."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from typing import List, Optional, Tuple

from . import __version__, detect, gosyms, proxyenv
from .envcfg import Settings, load_settings
from .patchers import base, cli_bin, langserver
from .patchers.base import BytePattern

CLI_PROCESS_NAMES = ("agy.exe", "agy")
UI_PROCESS_NAMES = ("language_server.exe", "language_server", "Antigravity.exe", "antigravity")

STATUS_MARK = {
    "patched": "[OK] применён",
    "would-patch": "[..] применим, ещё не пропатчен",
    "already": "[==] уже пропатчено",
    "not_found": "[??] сигнатура не найдена",
    "foreign": "[??] сборка не распознана",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-unlock",
        description="Снятие региональной блокировки Google Antigravity (CLI agy и IDE).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--shell",
        choices=("bash", "cmd", "powershell"),
        default=None,
        help=argparse.SUPPRESS,
    )
    sub = parser.add_subparsers(dest="command")

    def common(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--component",
            choices=("all", "cli", "ui"),
            default="all",
            help="что обрабатывать (по умолчанию: всё найденное)",
        )

    patch = sub.add_parser("patch", help="пропатчить найденные компоненты (действие по умолчанию)")
    common(patch)
    patch.add_argument("--dry-run", action="store_true", help="показать изменения без записи")
    patch.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждения")

    status = sub.add_parser("status", help="состояние компонентов и патчей (только чтение)")
    common(status)

    restore = sub.add_parser("restore", help="откатить патч из резервной копии")
    common(restore)
    restore.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждения")

    doctor = sub.add_parser("doctor", help="диагностика: компоненты, патчи, прокси, сетевой выход")
    common(doctor)
    doctor.add_argument("--no-net", action="store_true", help="не проверять внешний IP")

    diagnose = sub.add_parser(
        "diagnose",
        help="отчёт для разработчика: отпечаток бинарника и байты вокруг кандидатов",
    )
    common(diagnose)

    run = sub.add_parser(
        "run",
        help="запустить команду с прокси-переменными окружения (например: run -- agy -p \"привет\")",
    )
    run.add_argument("argv", nargs=argparse.REMAINDER, help="команда после --")

    proxy = sub.add_parser("proxy", help="прокси для agy: agy игнорирует системный прокси Windows")
    proxy_sub = proxy.add_subparsers(dest="proxy_command")
    proxy_sub.add_parser("status", help="показать все уровни прокси и вердикт")
    install = proxy_sub.add_parser(
        "install", help="прописать прокси в окружение пользователя (постоянно)"
    )
    install.add_argument(
        "address",
        nargs="?",
        help="адрес HTTP/SOCKS-прокси, например http://127.0.0.1:10809",
    )
    proxy_sub.add_parser("remove", help="убрать прокси из окружения пользователя")
    return parser


def _force_utf8_stdio() -> None:
    # Git Bash / Windows Terminal ожидают UTF-8, а Python на Windows по умолчанию
    # пишет в консоль в ANSI-кодировке — кириллица превращается в «?».
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def main(argv: Optional[List[str]] = None) -> int:
    _force_utf8_stdio()
    if sys.version_info < (3, 9):
        # Защита для точки входа из pip (agy_unlocker.cli:main): обёртки
        # фильтруют интерпретаторы сами, но сюда можно попасть и напрямую.
        version = "%d.%d.%d" % sys.version_info[:3]
        print(f"agy-unlock: требуется Python 3.9+, запущен Python {version}.", file=sys.stderr)
        print("Скачайте свежую версию: https://www.python.org/downloads/", file=sys.stderr)
        return 1
    args = build_parser().parse_args(argv)
    settings = load_settings()
    shell = args.shell or detect.guess_shell()
    command = args.command or "patch"
    handlers = {
        "patch": cmd_patch,
        "status": cmd_status,
        "restore": cmd_restore,
        "doctor": cmd_doctor,
        "diagnose": cmd_diagnose,
        "run": cmd_run,
        "proxy": cmd_proxy,
    }
    return handlers[command](args, settings, shell)


def resolve_targets(component: str, settings: Settings) -> List[Tuple[str, object]]:
    targets: List[Tuple[str, object]] = []
    if component in ("all", "cli"):
        targets.append(("cli", detect.find_cli(settings.cli_path)))
    if component in ("all", "ui"):
        targets.append(("ui", detect.find_langserver(settings.langserver_path)))
    return targets


def target_path(kind: str, info: object) -> object:
    return info.real_path if kind == "cli" else info.language_server


def target_title(kind: str) -> str:
    return "Antigravity CLI (agy)" if kind == "cli" else "Antigravity IDE (language_server)"


def confirm(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        answer = input(prompt)
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes", "д", "да")


def print_layers(statuses: List[base.LayerStatus]) -> None:
    for status in statuses:
        mark = STATUS_MARK.get(status.status, status.status)
        detail = f" — {status.detail}" if status.detail else ""
        print(f"    {mark}: {status.name}{detail}")


def shell_command(shell: str, arguments: str) -> str:
    if shell == "bash":
        return f"./agy-unlock {arguments}".rstrip()
    if shell == "powershell":
        return f".\\agy-unlock.ps1 {arguments}".rstrip()
    return f"agy-unlock.cmd {arguments}".rstrip()


def cmd_patch(args: argparse.Namespace, settings: Settings, shell: str) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    assume_yes = bool(getattr(args, "yes", False)) or settings.assume_yes
    found_any = False
    rc = 0
    for kind, info in resolve_targets(args.component, settings):
        if info is None:
            print(f"[--] {target_title(kind)}: установка не найдена, пропуск")
            continue
        found_any = True
        path = target_path(kind, info)
        print(f"\n=== {target_title(kind)} ===")
        print(f"    бинарник: {path}")
        if kind == "cli" and info.shim:
            print(f"    [!] обнаружен сторонний посредник: {info.command}")
            print("        патчим настоящий бинарник (.real), посредник не трогаем")
        procs = detect.running_processes(CLI_PROCESS_NAMES if kind == "cli" else UI_PROCESS_NAMES)
        if procs:
            print(f"    [!] запущены процессы: {', '.join(sorted(procs))}")
            if not assume_yes and not confirm("        завершить их? [y/N]: "):
                print("    пропускаем компонент")
                rc = 1
                continue
            if not detect.kill_processes(sorted(procs)):
                print("    [!] не удалось завершить процессы — пропускаем компонент")
                rc = 1
                continue
        patcher = cli_bin if kind == "cli" else langserver
        try:
            statuses = patcher.apply(path, dry_run=dry_run)
        except (base.PatchError, OSError) as exc:
            print(f"    [ERR] {exc}")
            rc = 1
            continue
        print_layers(statuses)
        if all(st.status in ("not_found", "foreign") for st in statuses):
            print("    [!] ни один слой не применим — пришлите разработчику вывод 'diagnose'")
            rc = 1
        if kind == "cli" and info.shim and not dry_run:
            if assume_yes or confirm("    убрать сторонний посредник (сохраним его как .xbox-shim.bak)? [y/N]: "):
                try:
                    parked = detect.normalize_cli_shim(info)
                except OSError as exc:
                    print(f"    [ERR] не удалось убрать посредника: {exc}")
                    rc = 1
                else:
                    print(f"    [OK] посредник убран -> {parked}")
                    print("         теперь команда 'agy' запускает пропатченный бинарник напрямую")
            else:
                print("    посредник оставлен: запускайте бинарник напрямую (agy.exe.real)")
    if not found_any:
        print("\nНичего не найдено. Установите Antigravity или укажите пути в .env (см. .env.example).")
        return 2
    if not dry_run:
        _auto_proxy_install(shell, settings)
    print()
    if dry_run:
        print("Это была репетиция (--dry-run). Для реального патча запустите:")
        print(f"    {shell_command(shell, 'patch')}")
    else:
        print("Готово. Дальше:")
        if args.component in ("all", "cli"):
            print("    • CLI:  agy --version   (при необходимости: agy login — с включённым VPN)")
        if args.component in ("all", "ui"):
            print("    • IDE:  запустите Antigravity как обычно")
        print(f"    • проверка состояния: {shell_command(shell, 'status')}")
    return rc


def _auto_proxy_install(shell: str, settings: Settings) -> None:
    """Переносит явно заданный или системный прокси в окружение пользователя.

    При TUN-VPN прокси может не быть вовсе: весь трафик уже идёт через VPN,
    поэтому отсутствие адреса не является ошибкой и ничего не устанавливается.
    """
    if os.name != "nt":
        return
    if proxyenv.current_env_proxy() or proxyenv.user_env_proxy():
        return
    source = settings.proxy or proxyenv.read_system_proxy()
    if not source:
        return
    proxyenv.install_user_proxy(source)
    origin = "AGY_PROXY" if settings.proxy else "системный прокси"
    print()
    print(f"[OK] обнаружен {origin} {proxyenv.normalize_proxy_url(source)},")
    print("     но Antigravity его не видит (читает только переменные окружения).")
    print("     Прокси автоматически прописан в окружение пользователя.")
    print(f"     Отмена: {shell_command(shell, 'proxy remove')}  (и перезапустите терминал/IDE)")


def cmd_status(args: argparse.Namespace, settings: Settings, shell: str) -> int:
    found_any = False
    for kind, info in resolve_targets(args.component, settings):
        if info is None:
            print(f"[--] {target_title(kind)}: установка не найдена")
            continue
        found_any = True
        path = target_path(kind, info)
        print(f"\n=== {target_title(kind)} ===")
        print(f"    бинарник: {path}")
        print(f"    бэкап:    {base.backup_info(path)}")
        if kind == "cli":
            if info.shim:
                print(f"    [!] сторонний посредник: {info.command} (патчим {info.real})")
            version = detect.probe_version(info.real_path)
            if version:
                print(f"    версия:   {version}")
        patcher = cli_bin if kind == "cli" else langserver
        try:
            statuses = patcher.scan(path)
        except OSError as exc:
            print(f"    [ERR] не удалось прочитать файл: {exc}")
            continue
        print_layers(statuses)
    if not found_any:
        print("Компоненты Antigravity не найдены.")
        print("Если установка нестандартная — задайте пути в .env (см. .env.example).")
        return 2
    print()
    print(f"Патч: {shell_command(shell, 'patch')}    Откат: {shell_command(shell, 'restore')}")
    return 0


DIAGNOSE_PROBES = {
    "x64": [
        BytePattern("80 78 08 00 74 ??"),
        BytePattern("80 78 08 00 0f 84"),
    ],
    "arm64": [
        BytePattern("?? 20 40 39"),
    ],
}
PROBE_CONTEXT_BEFORE = 8
PROBE_CONTEXT_AFTER = 24
PROBE_MAX_HITS = 6


def cmd_diagnose(args: argparse.Namespace, settings: Settings, shell: str) -> int:
    """Отчёт для разработчика, когда patch пишет «сигнатура не найдена».

    Печатает отпечаток бинарника, состояние слоёв и сырые байты вокруг
    похожих на гейт мест. Разработчик по такому отчёту снимает новую
    сигнатуру, не имея доступа к сборке пользователя.
    """
    print(f"agy-unlocker {__version__} — отчёт для разработчика")
    found_any = False
    for kind, info in resolve_targets(args.component, settings):
        if info is None:
            continue
        found_any = True
        path = target_path(kind, info)
        print(f"\n=== {target_title(kind)} ===")
        print(f"    бинарник: {path}")
        try:
            data = path.read_bytes()
        except OSError as exc:
            print(f"    [ERR] не удалось прочитать файл: {exc}")
            continue
        pe = gosyms.parse_pe(data)
        arch = gosyms.ARCH_NAMES.get(pe.machine, f"machine {pe.machine:#x}") if pe else "?"
        syms = gosyms.parse_symbols(data, pe) if pe else None
        digest = hashlib.sha256(data).hexdigest()[:16]
        print(f"    размер:   {base._fmt_size(len(data))}  sha256:{digest}…  arch: {arch}")
        build = gosyms.build_info(data)
        if build:
            print(f"    сборка Go: {build}")
        if syms:
            print(f"    символы Go: {len(syms.names)} функций (pclntab прочитан)")
        else:
            print("    символы Go: не удалось прочитать pclntab (имена функций будут «?»)")

        patcher = cli_bin if kind == "cli" else langserver
        try:
            statuses = patcher.scan(path)
        except OSError as exc:
            print(f"    [ERR] не удалось прочитать файл: {exc}")
            continue
        print("    слои патча:")
        for status in statuses:
            mark = STATUS_MARK.get(status.status, status.status)
            detail = f" — {status.detail}" if status.detail else ""
            print(f"      {mark}: {status.name}{detail}")

        if kind != "ui":
            continue
        probes = DIAGNOSE_PROBES.get(arch, [])
        if not probes:
            print(f"    [??] нет пробных сигнатур для архитектуры {arch}")
            continue
        for probe in probes:
            hits = probe.find_all(data)
            label = probe.tokens and " ".join(
                "??" if tok is None else f"{tok:02x}" for tok in probe.tokens
            )
            print(f"    пробы {label}: {len(hits)} вхождений")
            for off in hits[:PROBE_MAX_HITS]:
                va = gosyms.off_to_va(pe, off) if pe else None
                name = gosyms.enclosing_name(syms, va)
                start = max(0, off - PROBE_CONTEXT_BEFORE)
                end = min(len(data), off + PROBE_CONTEXT_AFTER)
                print(f"      off {off:#010x} va {va and f'{va:#x}' or '?'} func: {name or '?'}")
                print(f"        байты: {data[start:end].hex(' ')}")
            if len(hits) > PROBE_MAX_HITS:
                print(f"      … и ещё {len(hits) - PROBE_MAX_HITS}")
    if not found_any:
        print("Компоненты Antigravity не найдены.")
        return 2
    print()
    print("Пришлите весь вывод этой команды разработчику (github.com/unf0rg1v3n/agy-unlocker).")
    return 0


def cmd_restore(args: argparse.Namespace, settings: Settings, shell: str) -> int:
    assume_yes = bool(getattr(args, "yes", False)) or settings.assume_yes
    found_any = False
    rc = 0
    for kind, info in resolve_targets(args.component, settings):
        if info is None:
            print(f"[--] {target_title(kind)}: установка не найдена, пропуск")
            continue
        found_any = True
        path = target_path(kind, info)
        print(f"\n=== {target_title(kind)} ===")
        print(f"    бинарник: {path}")
        if not assume_yes and not confirm("    откатить к оригиналу? [y/N]: "):
            print("    отменено")
            continue
        try:
            base.restore_backup(path)
        except (base.BackupError, base.PatchError, OSError) as exc:
            print(f"    [ERR] {exc}")
            rc = 1
            continue
        print("    [OK] восстановлено из резервной копии")
    if not found_any:
        return 2
    print()
    print("Примечание: сторонние шимы (если были) этой командой не удаляются.")
    return rc


def cmd_doctor(args: argparse.Namespace, settings: Settings, shell: str) -> int:
    print(f"agy-unlocker {__version__}")
    rc = cmd_status(args, settings, shell)
    print("\n=== Прокси ===")
    _print_proxy_state(shell)
    print("\n=== Сеть ===")
    if getattr(args, "no_net", False) or not settings.net_check:
        print("    проверка IP отключена (--no-net или AGY_UNLOCKER_NO_NET)")
    else:
        egress = _egress_info()
        if egress:
            print(f"    внешний IP: {egress}")
            print("    ожидается страна из поддерживаемых регионов (US/EU и т.п.) — иначе VPN обязателен")
            if not (
                proxyenv.current_env_proxy()
                or proxyenv.user_env_proxy()
                or proxyenv.read_system_proxy()
            ):
                print("    если страна выше поддерживается, отдельный прокси не нужен:")
                print("         Antigravity будет использовать тот же сетевой выход (например, через TUN-VPN).")
                print("         Команда 'proxy install' в этом случае не требуется.")
        else:
            print("    [??] не удалось определить внешний IP (сеть недоступна?)")
    return rc


def _print_proxy_state(shell: str) -> None:
    env_proxy = proxyenv.current_env_proxy()
    sys_proxy = proxyenv.read_system_proxy()
    user_proxy = proxyenv.user_env_proxy()
    print(f"    окружение процесса: {env_proxy or 'не задано'}")
    if os.name == "nt":
        print(f"    системный (WinINet): {sys_proxy or 'не задан'}")
        print(f"    окружение пользователя: {user_proxy or 'не задано'}")
    if os.name == "nt" and sys_proxy and not user_proxy:
        print("    [!] agy игнорирует системный прокси и пойдёт напрямую -> 400 User location")
        print(f"        починка: {shell_command(shell, 'proxy install')}  (и перезапустите терминал/IDE)")
        print(f"        разовый запуск: {shell_command(shell, 'run -- agy ...')}")
    elif not (env_proxy or sys_proxy or user_proxy):
        print("    [--] HTTP/SOCKS-прокси не настроен. Для VPN в TUN-режиме это нормально.")
        print(f"         проверка маршрута VPN: {shell_command(shell, 'doctor')}")


def cmd_run(args: argparse.Namespace, settings: Settings, shell: str) -> int:
    argv = list(args.argv)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print("укажите команду после --, например:")
        print(f"    {shell_command(shell, 'run -- agy -p \"привет\"')}")
        return 2
    env = os.environ.copy()
    applied = proxyenv.current_env_proxy(env)
    if applied:
        print(f"прокси уже задан в окружении: {applied}")
    else:
        source = settings.proxy or proxyenv.read_system_proxy()
        if source:
            applied = proxyenv.normalize_proxy_url(source)
            for key in proxyenv.ENV_PROXY_KEYS:
                env[key] = applied
            print(f"прокси для дочернего процесса: {applied}")
        else:
            print("прокси не обнаружен — запускаем как есть (VPN в TUN-режиме или прямой выход)")
    try:
        result = subprocess.run(argv, env=env)
    except OSError as exc:
        print(f"не удалось запустить: {exc}")
        return 1
    return result.returncode


def cmd_proxy(args: argparse.Namespace, settings: Settings, shell: str) -> int:
    sub = getattr(args, "proxy_command", None) or "status"
    if sub == "status":
        _print_proxy_state(shell)
        return 0
    if sub == "install":
        source = (
            getattr(args, "address", None)
            or settings.proxy
            or proxyenv.current_env_proxy()
            or proxyenv.user_env_proxy()
            or proxyenv.read_system_proxy()
        )
        if not source:
            print("[--] HTTP/SOCKS-прокси не обнаружен ни в окружении, ни в системных настройках.")
            print("     Для VPN в TUN-режиме это нормально: прокси не нужен, ничего не установлено.")
            print(f"     Проверьте внешний IP: {shell_command(shell, 'doctor')}")
            print("     Если страна поддерживается Antigravity, запускайте IDE без 'proxy install'.")
            print("     Если VPN предоставляет локальный прокси, укажите его адрес и порт:")
            print(f"       {shell_command(shell, 'proxy install http://127.0.0.1:ПОРТ')}")
            print("       либо задайте AGY_PROXY=http://127.0.0.1:ПОРТ в .env")
            return 1
        if os.name != "nt":
            print("добавьте в ~/.bashrc / ~/.zshrc строки:")
            print(f'    export HTTPS_PROXY="{source}"')
            print(f'    export HTTP_PROXY="{source}"')
            print("и перезапустите shell.")
            return 0
        proxyenv.install_user_proxy(source)
        print(f"[OK] прокси {proxyenv.normalize_proxy_url(source)} записан в окружение пользователя.")
        print("     Новые процессы (включая IDE и language_server) подхватят его сразу;")
        print("     уже открытые терминалы/IDE — перезапустите.")
        return 0
    if sub == "remove":
        if os.name != "nt":
            print("удалите строки export HTTPS_PROXY/HTTP_PROXY из shell-конфига.")
            return 0
        deleted = proxyenv.remove_user_proxy()
        if deleted:
            print(f"[OK] удалено переменных: {deleted}. Перезапустите терминалы/IDE.")
        else:
            print("прокси-переменных в окружении пользователя не было.")
        return 0
    return 2


def _egress_info(timeout: int = 6) -> Optional[str]:
    try:
        with urllib.request.urlopen("https://ipinfo.io/json", timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
        org = data.get("org") or ""
        return f"{data.get('ip', '?')} ({data.get('country', '?')}) {org}".strip()
    except Exception:
        return None
