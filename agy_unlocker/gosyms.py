"""Чтение Go pclntab из PE-бинарника: имена функций по адресу.

Нужен только команде diagnose: сопоставляет найденные сигнатурой байты
с именем функции (например ``authclient.(*PersonalAuthValidator).Validate``),
чтобы по отчёту пользователя можно было снять новую сигнатуру без реверса
вслепую. Только stdlib; при любой неудаче возвращает None — diagnose
продолжает работать без имён.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import List, Optional, Tuple

PCLN_MAGICS = (b"\xf1\xff\xff\xff", b"\xf0\xff\xff\xff")


@dataclass
class PeInfo:
    machine: int  # 0x8664 = x64, 0xAA64 = arm64
    imagebase: int
    sections: List[Tuple[int, int, int]]  # (raw_start, raw_end, va_rva)


@dataclass
class GoSymbols:
    text_start: int  # VA первой функции
    entries: List[int]  # entryoff каждого (относительно text_start)
    names: List[str]
    end: int = 0  # entryoff хвостовой границы functab; 0 = неизвестна


def parse_pe(data: bytes) -> Optional[PeInfo]:
    if data[:2] != b"MZ":
        return None
    try:
        e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
        if data[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
            return None
        coff = e_lfanew + 4
        machine, nsections, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", data, coff)
        opt = coff + 20
        magic = struct.unpack_from("<H", data, opt)[0]
        if magic == 0x20B:  # PE32+
            imagebase = struct.unpack_from("<Q", data, opt + 24)[0]
        else:
            imagebase = struct.unpack_from("<I", data, opt + 28)[0]
        table = opt + opt_size
        sections = []
        for i in range(nsections):
            base = table + i * 40
            vsize, va, rawsize, raw = struct.unpack_from("<IIII", data, base + 8)
            if rawsize:
                sections.append((raw, raw + rawsize, va))
        return PeInfo(machine=machine, imagebase=imagebase, sections=sections)
    except (struct.error, IndexError):
        return None


def off_to_va(pe: PeInfo, off: int) -> Optional[int]:
    for start, end, rva in pe.sections:
        if start <= off < end:
            return pe.imagebase + rva + (off - start)
    return None


def _find_pclntab(data: bytes, min_nfunc: int = 1000) -> Optional[int]:
    for magic in PCLN_MAGICS:
        for minlc in (b"\x01", b"\x04"):
            header = magic + b"\x00\x00" + minlc + b"\x08"
            i = data.find(header)
            while i != -1:
                vals = struct.unpack_from("<9q", data, i + 8)
                if min_nfunc <= vals[0] <= 2_000_000 and 0 < vals[1] < 500_000:
                    return i
                i = data.find(header, i + 1)
    return None


def parse_symbols(data: bytes, pe: PeInfo, min_nfunc: int = 1000) -> Optional[GoSymbols]:
    base = _find_pclntab(data, min_nfunc)
    if base is None:
        return None
    try:
        nfunc, nfiles, text_start, funcname_off, _cu, _file, _pctab, pcln_off, _x = (
            struct.unpack_from("<9q", data, base + 8)
        )
        if text_start == 0:
            # некоторые сборки обнуляют textStart в заголовке — берём начало .text
            text_start = pe.imagebase + pe.sections[0][2]
        fbase = base + pcln_off
        entries: List[int] = []
        names: List[str] = []
        for idx in range(nfunc):
            entry_off, func_off = struct.unpack_from("<II", data, fbase + idx * 8)
            name_off = struct.unpack_from("<i", data, fbase + func_off + 4)[0]
            nstart = base + funcname_off + name_off
            nend = data.find(b"\x00", nstart)
            if nend == -1 or entry_off < 0:
                return None
            entries.append(entry_off)
            names.append(data[nstart:nend].decode("utf-8", "replace"))
        # хвостовая запись functab — граница последней функции
        end = struct.unpack_from("<I", data, fbase + nfunc * 8)[0]
        return GoSymbols(text_start=text_start, entries=entries, names=names, end=end)
    except (struct.error, IndexError):
        return None


def enclosing_name(syms: Optional[GoSymbols], va: Optional[int]) -> Optional[str]:
    """Имя функции, содержащей VA, или None."""
    if syms is None or va is None:
        return None
    rel = va - syms.text_start
    if syms.end and rel >= syms.end:
        return None
    lo, hi = 0, len(syms.entries) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        entry = syms.entries[mid]
        if rel < entry:
            hi = mid - 1
        elif mid + 1 < len(syms.entries) and rel >= syms.entries[mid + 1]:
            lo = mid + 1
        else:
            return syms.names[mid]
    return None


def build_info(data: bytes) -> Optional[str]:
    """Строка версии Go из buildinfo (например «go1.28-20261207-RC00 cl/…»)."""
    i = data.find(b"\xff Go buildinf:")
    if i == -1:
        return None
    chunk = data[i : i + 512]
    pos = chunk.find(b"go1.")
    if pos == -1:
        return None
    end = chunk.find(b"\x00", pos)
    if end == -1 or end - pos > 200:
        end = pos + 200
    return chunk[pos:end].decode("ascii", "replace")


ARCH_NAMES = {0x8664: "x64", 0xAA64: "arm64", 0x14C: "x86"}
