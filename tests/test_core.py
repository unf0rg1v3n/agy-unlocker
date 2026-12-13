"""Юнит-тесты agy-unlocker (stdlib unittest, без внешних зависимостей)."""

import io
import os
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from agy_unlocker import cli, detect, gosyms, proxyenv
from agy_unlocker.envcfg import Settings, _parse_dotenv
from agy_unlocker.patchers import base, cli_bin, langserver


class BytePatternTests(unittest.TestCase):
    def test_wildcard_matches_any_byte_including_newline(self):
        pattern = base.BytePattern("80 78 08 00 74 ??")
        data = b"\x00\x80\x78\x08\x00\x74\x0a\xff"
        self.assertEqual(pattern.find(data), 1)
        self.assertEqual(pattern.find_all(data), [1])

    def test_no_false_match(self):
        pattern = base.BytePattern("80 78 08 00 74 ??")
        self.assertEqual(pattern.find(b"\x80\x78\x08\x00\x75\x00"), -1)


class GateTests(unittest.TestCase):
    SEQ_X64 = bytes.fromhex("4885c00f84aabbccdd807808000f85eeff1122")

    def _blob(self):
        return b"\x90" * 8 + self.SEQ_X64 + b"\x90" * 8

    def test_gate_applies_at_offset(self):
        layer = base.gate_layer(cli_bin.GATE_X64)
        updated, status = layer(self._blob())
        self.assertEqual(status.status, "patched")
        self.assertIn(bytes.fromhex("4885c090"), updated)
        self.assertNotIn(bytes.fromhex("80780800"), updated[8:27])

    def test_gate_idempotent(self):
        layer = base.gate_layer(cli_bin.GATE_X64)
        updated, first = layer(self._blob())
        self.assertEqual(first.status, "patched")
        again, second = layer(updated)
        self.assertIsNone(again)
        self.assertEqual(second.status, "already")

    def test_gate_foreign(self):
        layer = base.gate_layer(cli_bin.GATE_X64)
        updated, status = layer(b"\x00" * 64)
        self.assertIsNone(updated)
        self.assertEqual(status.status, "not_found")


class StringLayerTests(unittest.TestCase):
    def test_literals_same_length(self):
        self.assertEqual(len(b"ineligible"), len(b"inexigible"))

    def test_rename_all_occurrences(self):
        layer = base.string_layer("test", b"ineligible", b"inexigible")
        data = b'json:"ineligible_tiers,omitempty" name=ineligible'
        updated, status = layer(data)
        self.assertEqual(status.status, "patched")
        self.assertEqual(updated.count(b"inexigible"), 2)
        self.assertNotIn(b"ineligible", updated)

    def test_foreign_build(self):
        layer = base.string_layer("test", b"ineligible", b"inexigible")
        updated, status = layer(b"\x00" * 32)
        self.assertIsNone(updated)
        self.assertEqual(status.status, "foreign")


class LangserverV2GateTests(unittest.TestCase):
    """Новые сборки (2.40+): доступ к стеку через disp32 вместо disp8."""

    SEQ_X64_V2 = bytes.fromhex(
        "807808007447" + "488b942490000000" + "48895060" + "488b942498000000" + "48895068"
    )
    SEQ_ARM64_V2 = bytes.fromhex("64204039a4010036e4174aa9641406a9")

    def test_x64_v2_gate_patches_and_is_idempotent(self):
        layer = base.gate_layer(langserver.GATE_X64_V2)
        blob = b"\x90" * 8 + self.SEQ_X64_V2 + b"\x90" * 8
        updated, status = layer(blob)
        self.assertEqual(status.status, "patched")
        self.assertIn(bytes.fromhex("c64008019090"), updated)
        # v1-слой на новой сборке молчит
        _, old_status = base.gate_layer(langserver.GATE_X64)(blob)
        self.assertEqual(old_status.status, "not_found")
        # повторный запуск: уже пропатчено
        _, second = base.gate_layer(langserver.GATE_X64_V2)(updated)
        self.assertEqual(second.status, "already")

    def test_x64_v1_gate_not_confused_by_v2_bytes(self):
        layer = base.gate_layer(langserver.GATE_X64)
        blob = b"\x90" * 8 + self.SEQ_X64_V2 + b"\x90" * 8
        _, status = layer(blob)
        self.assertEqual(status.status, "not_found")

    def test_arm64_v2_gate_patches(self):
        layer = base.gate_layer(langserver.GATE_ARM64_V2)
        blob = b"\x00" * 8 + self.SEQ_ARM64_V2 + b"\x00" * 8
        updated, status = layer(blob)
        self.assertEqual(status.status, "patched")
        self.assertIn(bytes.fromhex("2800805264200039"), updated)
        _, second = base.gate_layer(langserver.GATE_ARM64_V2)(updated)
        self.assertEqual(second.status, "already")

    def test_apply_reports_all_four_layers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "language_server.exe"
            path.write_bytes(b"\x90" * 8 + self.SEQ_X64_V2 + b"\x90" * 8)
            statuses = langserver.apply(path, dry_run=True)
            self.assertEqual(len(statuses), 4)
            self.assertEqual(statuses[0].status, "not_found")
            self.assertEqual(statuses[1].status, "would-patch")
            self.assertEqual(statuses[2].status, "not_found")
            self.assertEqual(statuses[3].status, "not_found")


class GoSymbolsTests(unittest.TestCase):
    @staticmethod
    def _synthetic() -> bytes:
        """Синтетический pclntab: 2 функции, layout как в go1.20+."""
        header = b"\xf1\xff\xff\xff\x00\x00\x01\x08"
        fields = struct.pack(
            "<9q",
            2,  # nfunc
            1,  # nfiles
            0x140001000,  # textStart
            128,  # funcnameOffset
            160,  # cuOffset
            192,  # filetabOffset
            224,  # pctabOffset
            256,  # pclnOffset (functab отсюда)
            0,
        )
        names = b"my/pkg.FuncOne\x00my/pkg.(*Other).FuncTwo\x00"
        functab = (
            struct.pack("<II", 0x0, 24)  # entry 0x0 -> _func at fbase+24
            + struct.pack("<II", 0x40, 32)  # entry 0x40 -> _func at fbase+32
            + struct.pack("<II", 0x80, 0)  # хвост-граница
        )
        func0 = struct.pack("<ii", 0x0, 0)  # entryoff, nameOff
        func1 = struct.pack("<ii", 0x40, 15)  # nameOff: вторая строка имён
        blob = bytearray(header + fields)
        blob += b"\x00" * (128 - len(blob))
        blob += names
        blob += b"\x00" * (256 - len(blob))
        blob += functab
        blob += func0 + func1
        return bytes(blob)

    def test_parse_symbols_and_enclosing(self):
        blob = self._synthetic()
        pe = gosyms.PeInfo(
            machine=0x8664,
            imagebase=0x140000000,
            sections=[(0, len(blob), 0x1000)],
        )
        syms = gosyms.parse_symbols(blob, pe, min_nfunc=2)
        self.assertIsNotNone(syms)
        self.assertEqual(syms.names[0], "my/pkg.FuncOne")
        # VA первой функции
        self.assertEqual(gosyms.enclosing_name(syms, 0x140001000), "my/pkg.FuncOne")
        # VA внутри второй функции (entry 0x40..0x80)
        self.assertEqual(gosyms.enclosing_name(syms, 0x140001041), "my/pkg.(*Other).FuncTwo")
        self.assertIsNone(gosyms.enclosing_name(syms, 0x140009000))

    def test_parse_pe_rejects_non_pe(self):
        self.assertIsNone(gosyms.parse_pe(b"not a pe file at all"))

    def test_build_info(self):
        blob = b"\xff Go buildinf:" + b"\x00" * 16 + b"go1.28-20261207-RC00 cl/123 +abc\x00"
        self.assertIn("go1.28-20261207-RC00", gosyms.build_info(blob))
        self.assertIsNone(gosyms.build_info(b"no build info here"))


class DiagnoseTests(unittest.TestCase):
    @staticmethod
    def _fake_pe(seq: bytes) -> bytes:
        """Мини-PE с одной секцией: достаточно, чтобы parse_pe определил arch."""
        raw_off = 512
        dos = bytearray(0x40)
        dos[0:2] = b"MZ"
        struct.pack_into("<I", dos, 0x3C, 0x40)
        pe = bytearray()
        pe += b"PE\x00\x00"
        pe += struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, 240, 0x22)
        opt = struct.pack("<H", 0x20B) + b"\x00" * 22 + struct.pack("<Q", 0x140000000)
        pe += opt.ljust(240, b"\x00")
        pe += b".text\x00\x00\x00" + struct.pack("<IIII", len(seq) + 16, 0x1000, len(seq) + 16, raw_off)
        pe += b"\x00" * 16
        blob = bytearray(dos + pe)
        blob[raw_off : raw_off + len(seq)] = seq
        return bytes(blob)

    def test_diagnose_reports_layers_and_probes(self):
        seq = bytes.fromhex("807808007447488b94249000000048895060")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "language_server.exe"
            path.write_bytes(self._fake_pe(b"\x90" * 16 + seq + b"\x90" * 16))
            output = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_LANGSERVER_PATH": str(path)}), \
                    redirect_stdout(output):
                rc = cli.main(["--shell", "cmd", "diagnose"])
        self.assertEqual(rc, 0)
        text = output.getvalue()
        self.assertIn("arch: x64", text)
        self.assertIn("v2 (x64)", text)
        self.assertIn("пробы 80 78 08 00 74 ??", text)
        self.assertIn("func: ?", text)  # pclntab в мини-PE нет: имена функций «?»


class BackupTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agy.exe"
            original = os.urandom(2048)
            path.write_bytes(original)
            base.ensure_backup(path)
            self.assertIn("ок", base.backup_info(path))
            patched = bytearray(original)
            patched[0] ^= 0xFF
            base.atomic_write(path, bytes(patched))
            base.restore_backup(path)
            self.assertEqual(path.read_bytes(), original)
            bak, sidecar = base.backup_paths(path)
            self.assertFalse(bak.exists())
            self.assertFalse(sidecar.exists())

    def test_tampered_backup_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agy.exe"
            path.write_bytes(os.urandom(512))
            base.ensure_backup(path)
            bak, _ = base.backup_paths(path)
            with open(bak, "r+b") as fh:
                fh.seek(0)
                fh.write(b"XXXX")
            with self.assertRaises(base.BackupError):
                base.ensure_backup(path)


class ApplyToFileTests(unittest.TestCase):
    def _langserver_blob(self):
        seq = bytes(
            [0x80, 0x78, 0x08, 0x00, 0x74, 0x55]
            + [0x48, 0x8B, 0x4C, 0x24, 0x30]
            + [0x48, 0x89, 0x7D, 0x60]
        )
        return b"\x90" * 4 + seq + b"\x90" * 4

    def test_dry_run_then_real_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "language_server.exe"
            blob = self._langserver_blob()
            path.write_bytes(blob)
            statuses = langserver.apply(path, dry_run=True)
            self.assertEqual(statuses[0].status, "would-patch")
            self.assertEqual(path.read_bytes(), blob)
            statuses = langserver.apply(path)
            self.assertEqual(statuses[0].status, "patched")
            bak, _ = base.backup_paths(path)
            self.assertTrue(bak.exists())
            # повторный патч: уже пропатчено
            statuses = langserver.apply(path)
            self.assertEqual(statuses[0].status, "already")


class DotenvTests(unittest.TestCase):
    def test_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                "# comment\nAGY_CLI_PATH=C:\\x\\agy.exe\n\nFLAG='true'\n",
                encoding="utf-8",
            )
            values = _parse_dotenv(path)
            self.assertEqual(values["AGY_CLI_PATH"], r"C:\x\agy.exe")
            self.assertEqual(values["FLAG"], "true")


class DetectTests(unittest.TestCase):
    def test_find_cli_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agy.exe"
            path.write_bytes(b"MZ")
            info = detect.find_cli(str(path))
            self.assertIsNotNone(info)
            self.assertEqual(info.real_path, path)

    def test_find_cli_explicit_missing(self):
        self.assertIsNone(detect.find_cli("/nonexistent/path/agy.exe"))

    def test_candidates_return_list(self):
        self.assertIsInstance(detect.cli_candidates(), list)
        self.assertIsInstance(detect.langserver_candidates(), list)


class ProxyEnvTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(proxyenv.normalize_proxy_url("127.0.0.1:10809"), "http://127.0.0.1:10809")
        self.assertEqual(proxyenv.normalize_proxy_url("socks5://127.0.0.1:10808"), "socks5://127.0.0.1:10808")
        self.assertEqual(proxyenv.normalize_proxy_url("   "), "")

    def test_current_env_proxy(self):
        self.assertEqual(proxyenv.current_env_proxy({"HTTPS_PROXY": "http://x:1"}), "http://x:1")
        self.assertEqual(proxyenv.current_env_proxy({"http_proxy": "http://y:2"}), "http://y:2")
        self.assertIsNone(proxyenv.current_env_proxy({}))


class AutoProxyInstallTests(unittest.TestCase):
    """Автопрокси в cmd_patch: переменные прописываются сами, только если есть
    системный прокси и нет переменных окружения (иначе agy уйдёт напрямую
    и ответит 400 User location is not supported)."""

    SEQ_X64 = bytes.fromhex("4885c00f84aabbccdd807808000f85eeff1122")

    def _no_proxy_env(self):
        return (
            mock.patch.object(cli.proxyenv, "current_env_proxy", return_value=None),
            mock.patch.object(cli.proxyenv, "user_env_proxy", return_value=None),
        )

    def test_installs_when_only_system_proxy(self):
        p_env, p_user = self._no_proxy_env()
        with p_env, p_user, \
                mock.patch.object(cli.os, "name", "nt"), \
                mock.patch.object(cli.proxyenv, "read_system_proxy", return_value="127.0.0.1:10809"), \
                mock.patch.object(cli.proxyenv, "install_user_proxy") as install:
            cli._auto_proxy_install("bash", Settings())
        install.assert_called_once_with("127.0.0.1:10809")

    def test_installs_explicit_agy_proxy_without_system_proxy(self):
        p_env, p_user = self._no_proxy_env()
        settings = Settings(proxy="http://127.0.0.1:10810")
        with p_env, p_user, \
                mock.patch.object(cli.os, "name", "nt"), \
                mock.patch.object(cli.proxyenv, "read_system_proxy", return_value=None), \
                mock.patch.object(cli.proxyenv, "install_user_proxy") as install:
            cli._auto_proxy_install("bash", settings)
        install.assert_called_once_with("http://127.0.0.1:10810")

    def test_skips_when_env_or_user_proxy_exists(self):
        p_user = mock.patch.object(cli.proxyenv, "user_env_proxy", return_value=None)
        with p_user, \
                mock.patch.object(cli.os, "name", "nt"), \
                mock.patch.object(cli.proxyenv, "current_env_proxy", return_value="http://x:1"), \
                mock.patch.object(cli.proxyenv, "read_system_proxy") as read, \
                mock.patch.object(cli.proxyenv, "install_user_proxy") as install:
            cli._auto_proxy_install("bash", Settings())
        install.assert_not_called()
        read.assert_not_called()

        p_env = mock.patch.object(cli.proxyenv, "current_env_proxy", return_value=None)
        p_user2 = mock.patch.object(cli.proxyenv, "user_env_proxy", return_value="http://y:2")
        with p_env, p_user2, \
                mock.patch.object(cli.os, "name", "nt"), \
                mock.patch.object(cli.proxyenv, "read_system_proxy") as read2, \
                mock.patch.object(cli.proxyenv, "install_user_proxy") as install2:
            cli._auto_proxy_install("bash", Settings())
        install2.assert_not_called()
        read2.assert_not_called()

    def test_skips_without_system_proxy(self):
        p_env, p_user = self._no_proxy_env()
        with p_env, p_user, \
                mock.patch.object(cli.os, "name", "nt"), \
                mock.patch.object(cli.proxyenv, "read_system_proxy", return_value=None), \
                mock.patch.object(cli.proxyenv, "install_user_proxy") as install:
            cli._auto_proxy_install("bash", Settings())
        install.assert_not_called()

    def test_skips_on_posix(self):
        with mock.patch.object(cli.os, "name", "posix"), \
                mock.patch.object(cli.proxyenv, "install_user_proxy") as install:
            cli._auto_proxy_install("bash", Settings())
        install.assert_not_called()

    def test_patch_triggers_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agy.exe"
            path.write_bytes(b"\x90" * 8 + self.SEQ_X64 + b"\x90" * 8)
            p_env, p_user = self._no_proxy_env()
            with mock.patch.dict(os.environ, {"AGY_CLI_PATH": str(path)}), \
                    p_env, p_user, \
                    mock.patch.object(cli.detect, "running_processes", return_value=set()), \
                    mock.patch.object(cli.os, "name", "nt"), \
                    mock.patch.object(cli.proxyenv, "read_system_proxy", return_value="127.0.0.1:10809"), \
                    mock.patch.object(cli.proxyenv, "install_user_proxy") as install:
                rc = cli.main(["--shell", "bash", "patch", "-y", "--component", "cli"])
            self.assertEqual(rc, 0)
            install.assert_called_once_with("127.0.0.1:10809")
            bak, _ = base.backup_paths(path)
            self.assertTrue(bak.exists())

    def test_dry_run_does_not_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agy.exe"
            path.write_bytes(b"\x90" * 8 + self.SEQ_X64 + b"\x90" * 8)
            p_env, p_user = self._no_proxy_env()
            with mock.patch.dict(os.environ, {"AGY_CLI_PATH": str(path)}), \
                    p_env, p_user, \
                    mock.patch.object(cli.detect, "running_processes", return_value=set()), \
                    mock.patch.object(cli.os, "name", "nt"), \
                    mock.patch.object(cli.proxyenv, "read_system_proxy", return_value="127.0.0.1:10809"), \
                    mock.patch.object(cli.proxyenv, "install_user_proxy") as install:
                rc = cli.main(["--shell", "bash", "patch", "--dry-run", "-y", "--component", "cli"])
            self.assertEqual(rc, 0)
            install.assert_not_called()
            bak, _ = base.backup_paths(path)
            self.assertFalse(bak.exists())


class ProxyCommandTests(unittest.TestCase):
    def test_install_without_proxy_explains_tun(self):
        output = io.StringIO()
        with mock.patch.object(cli, "load_settings", return_value=Settings()), \
                mock.patch.object(cli.os, "name", "nt"), \
                mock.patch.object(cli.proxyenv, "current_env_proxy", return_value=None), \
                mock.patch.object(cli.proxyenv, "user_env_proxy", return_value=None), \
                mock.patch.object(cli.proxyenv, "read_system_proxy", return_value=None), \
                mock.patch.object(cli.proxyenv, "install_user_proxy") as install, \
                redirect_stdout(output):
            rc = cli.main(["--shell", "cmd", "proxy", "install"])
        self.assertEqual(rc, 1)
        install.assert_not_called()
        self.assertIn("Для VPN в TUN-режиме это нормально", output.getvalue())
        self.assertIn("proxy install http://127.0.0.1:ПОРТ", output.getvalue())

    def test_install_accepts_explicit_address(self):
        output = io.StringIO()
        with mock.patch.object(cli, "load_settings", return_value=Settings()), \
                mock.patch.object(cli.os, "name", "nt"), \
                mock.patch.object(cli.proxyenv, "install_user_proxy") as install, \
                redirect_stdout(output):
            rc = cli.main([
                "--shell", "cmd", "proxy", "install", "http://127.0.0.1:10809",
            ])
        self.assertEqual(rc, 0)
        install.assert_called_once_with("http://127.0.0.1:10809")

    def test_install_uses_persisted_user_proxy(self):
        output = io.StringIO()
        with mock.patch.object(cli, "load_settings", return_value=Settings()), \
                mock.patch.object(cli.os, "name", "nt"), \
                mock.patch.object(cli.proxyenv, "current_env_proxy", return_value=None), \
                mock.patch.object(cli.proxyenv, "user_env_proxy", return_value="http://127.0.0.1:10809"), \
                mock.patch.object(cli.proxyenv, "read_system_proxy") as read_system, \
                mock.patch.object(cli.proxyenv, "install_user_proxy") as install, \
                redirect_stdout(output):
            rc = cli.main(["--shell", "cmd", "proxy", "install"])
        self.assertEqual(rc, 0)
        read_system.assert_not_called()
        install.assert_called_once_with("http://127.0.0.1:10809")

    def test_doctor_accepts_tun_without_proxy(self):
        output = io.StringIO()
        args = cli.build_parser().parse_args(["doctor"])
        with mock.patch.object(cli, "cmd_status", return_value=0), \
                mock.patch.object(cli.os, "name", "nt"), \
                mock.patch.object(cli, "_egress_info", return_value="217.217.110.29 (AT)"), \
                mock.patch.object(cli.proxyenv, "current_env_proxy", return_value=None), \
                mock.patch.object(cli.proxyenv, "user_env_proxy", return_value=None), \
                mock.patch.object(cli.proxyenv, "read_system_proxy", return_value=None), \
                redirect_stdout(output):
            rc = cli.cmd_doctor(args, Settings(), "cmd")
        self.assertEqual(rc, 0)
        self.assertIn("Для VPN в TUN-режиме это нормально", output.getvalue())
        self.assertIn("Команда 'proxy install' в этом случае не требуется", output.getvalue())


class NormalizeShimTests(unittest.TestCase):
    def test_shim_layout_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shim = tmp_path / "agy.exe"
            real = tmp_path / "agy.exe.real"
            shim.write_bytes(b"SHIM")
            real.write_bytes(b"REAL")
            base.ensure_backup(real)

            info = detect.CliInstall(command=shim, real=real, shim=True, third_party=True)
            parked = detect.normalize_cli_shim(info)

            self.assertEqual(shim.read_bytes(), b"REAL")
            self.assertEqual(parked.read_bytes(), b"SHIM")
            self.assertFalse(real.exists())
            self.assertFalse(info.shim)
            # бэкап и метаданные переехали на agy.exe
            bak, sidecar = base.backup_paths(shim)
            self.assertTrue(bak.exists())
            self.assertTrue(sidecar.exists())
            # restore работает уже по новому имени
            shim.write_bytes(b"TAMPERED")
            base.restore_backup(shim)
            self.assertEqual(shim.read_bytes(), b"REAL")


if __name__ == "__main__":
    unittest.main()
