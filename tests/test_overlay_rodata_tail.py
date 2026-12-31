"""#312: an overlay's unsplit `.rodata` sits in the `{type: bin}` gap right after its code segment.

Discovered N64 overlays (`consoles/n64/code.py`) end at their last return and put `{type: bin, start: end}` right
after them so splat does not disassemble `.rodata`/`.data` as code. Their `.rodata` (switch jump tables, float
constants) lives in that trailing `bin` gap at the same `rom_offset - vram` mapping as the overlay's functions.

The reader uses that trailing `bin` gap ONLY for read-only data (`.rodata`, `.rdata`, `.lit4`, `.lit8`), never for
writable `.data` or `.bss` (discovered overlays never declare `.bss`, so `.bss` addresses must return `None` rather
than unrelated ROM bytes). It never crosses into the next mapped segment, past EOF, before the segment's start, or
into declared `.bss` / `pad` / non-splat / missing-config gaps. A function's own switch jump table (whose entries
jump inside the function itself) selects the caller's own overlay tail even when another overlay maps over that
VRAM; other ambiguous multi-overlay reads raise on direct `reader()` calls and turn into link problems (`exact=False`,
keeping the instruction score, diff, and recorded attempt) inside `match.link`. `read_data` never returns unrelated
ROM bytes for `.bss` (main's, an overlay's, or an offset inside a `.bss` array), only verified trailing jump tables.

These objects are assembled here word by word so every test runs offline without external compilers.
"""

import hashlib
import importlib.util
import json
import shutil
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from decompnet.app.engine import RomNetwork
from decompnet.app.engine.core import Core, _RomData
from decompnet.app.engine.judging import JudgeMixin
from decompnet.network import NetworkError
from decompnet.rom import match, split
from decompnet.rom.split import Segment
from decompnet.rom.symbols import Symbol, SymbolTable

# Hand-built MIPS ELF constants (same layout as tests/test_rom_jump_table.py)
ELF_HEADER_BYTES, SECTION_HEADER_BYTES, SYMBOL_BYTES, RELOCATION_BYTES = 52, 40, 16, 8
SHT_PROGBITS, SHT_SYMTAB, SHT_STRTAB, SHT_NOBITS, SHT_REL = 1, 2, 3, 8, 9
SHF_WRITE, SHF_ALLOC, SHF_EXECINSTR, SHF_MIPS_GPREL = 1, 2, 4, 0x10000000
STB_LOCAL, STB_GLOBAL = 0, 1
STT_OBJECT, STT_FUNC, STT_SECTION = 1, 2, 3

TEXT, DATA_SEC, SYMTAB, STRTAB, REL_TEXT, REL_DATA = 1, 2, 3, 4, 5, 6

# Exact #312 segment geometry from an N64 ROM with two discovered overlays:
#   code_801377C0: ROM 0xBF500..0xD1B20, VRAM 0x801377C0..0x80149DE0 (delta = -0x7FF782C0)
#   bin tail 1:    ROM 0xD1B20..0xFB430 (holds func_801497A8's jump table at VRAM 0x8014A640 -> ROM 0xD2380)
#   code_8014E040: ROM 0xFB430..0xFD420, VRAM 0x8014E040..0x80150030 (delta = -0x7FF52C10)
#   bin tail 2:    ROM 0xFD420..0x100000 (holds func_8014E3D0's jump table at VRAM 0x801504FC -> ROM 0xFD8EC)
OVL1_ROM, OVL1_END, OVL1_VRAM = 0xBF500, 0xD1B20, 0x801377C0
OVL2_ROM, OVL2_END, OVL2_VRAM = 0xFB430, 0xFD420, 0x8014E040
ROM_SIZE = 0x100000

FN1_NAME, FN1_VRAM, FN1_ROM = "func_801497A8", 0x801497A8, 0xD14E8
FN1_JTBL_VRAM, FN1_JTBL_ROM = 0x8014A640, 0xD2380
FN1_FLOAT_VRAM, FN1_FLOAT_ROM = 0x8014A660, 0xD23A0
FN1_BSS_VRAM, FN1_BSS_ROM = 0x8014B000, 0xD2D40

FN2_NAME, FN2_VRAM, FN2_ROM = "func_8014E3D0", 0x8014E3D0, 0xFB7C0
FN2_JTBL_VRAM, FN2_JTBL_ROM = 0x801504FC, 0xFD8EC

CASES = (0x20, 0x2C, 0x38, 0x44)
ENTRIES = (0x00, 0x04, 0x08, 0x0C)
HI16_AT, LO16_AT = 0x00, 0x08

# lui $at,%hi(tbl); addu $at,$at,$a0; lw $v0,%lo(tbl)($at); jr $v0; nop; ..., then four case bodies
SWITCH_CODE = [
    0x3C010000, 0x00240821, 0x8C220000, 0x00400008, 0x00000000, 0x00000000, 0x00000000, 0x00000000,
    0x2402000B, 0x03E00008, 0x00000000,
    0x24020016, 0x03E00008, 0x00000000,
    0x24020021, 0x03E00008, 0x00000000,
    0x2402002C, 0x03E00008, 0x00000000,
]

# lui $at,%hi(flt); lwc1 $f0,%lo(flt)($at); jr $ra; nop
FLOAT_CODE = [0x3C010000, 0xC4200000, 0x03E00008, 0x00000000]
FLOAT_HI_AT, FLOAT_LO_AT = 0x00, 0x04
FLOAT_1_5 = struct.unpack(">I", struct.pack(">f", 1.5))[0]
FLOAT_2_5 = struct.unpack(">I", struct.pack(">f", 2.5))[0]

# lui $at,%hi(val); lw $v0,%lo(val)($at); jr $ra; nop (fixed-address word load)
FLAT_LOAD_CODE = [0x3C010000, 0x8C220000, 0x03E00008, 0x00000000]


def _words(values: list[int], order: str = ">") -> bytes:
    return b"".join(v.to_bytes(4, "big" if order == ">" else "little") for v in values)


def _elf(sections: list[tuple[str, int, int, int, bytes, int, int]], order: str = ">",
         sizes: dict[int, int] | None = None) -> bytes:
    names = b"\0" + b"".join(name.encode() + b"\0" for name, *_ in sections) + b".shstrtab\0"
    body = bytearray(ELF_HEADER_BYTES)
    headers, name_at = [bytes(SECTION_HEADER_BYTES)], 1
    sizes = sizes or {}
    for idx, (name, kind, flags, address, data, link, info) in enumerate(
        sections + [(".shstrtab", SHT_STRTAB, 0, 0, names, 0, 0)], start=1
    ):
        entry = SYMBOL_BYTES if kind == SHT_SYMTAB else (RELOCATION_BYTES if kind == SHT_REL else 0)
        sh_size = sizes.get(idx, len(data))
        headers.append(struct.pack(order + "10I", name_at, kind, flags, address, len(body), sh_size, link, info,
                                   4, entry))
        body += data
        name_at += len(name) + 1
    ident = b"\x7fELF" + bytes([1, 1 if order == "<" else 2, 1]) + bytes(9)
    header = (ident + struct.pack(order + "HHIIIIIHHHHHH", 2, 8, 1, 0x80000400, 0, len(body), 0,
                                  ELF_HEADER_BYTES, 32, 0, SECTION_HEADER_BYTES, len(headers), len(headers) - 1))
    return bytes(header) + bytes(body[ELF_HEADER_BYTES:]) + b"".join(headers)


def _symbols(entries: list[tuple[str, int, int, int, int, int]], order: str = ">") -> tuple[bytes, bytes]:
    strings, table = bytearray(b"\0"), bytearray(SYMBOL_BYTES)
    for name, value, size, bind, kind, shndx in entries:
        table += struct.pack(order + "IIIBBH", len(strings), value, size, bind << 4 | kind, 0, shndx)
        strings += name.encode() + b"\0"
    return bytes(table), bytes(strings)


def _relocations(entries: list[tuple[int, int, int]], order: str = ">") -> bytes:
    return b"".join(struct.pack(order + "II", off, symidx << 8 | rtype) for off, rtype, symidx in entries)


def _candidate_obj(fn_name: str, code: list[int], data_words: list[int],
                   text_relocs: tuple[tuple[int, int], ...],
                   data_relocs: list[tuple[int, int]] = (),
                   data_name: str = "", order: str = ">", *,
                   data_sec: str = ".rodata", data_flags: int = SHF_ALLOC,
                   data_type: int = SHT_PROGBITS) -> bytes:
    """Build a MIPS candidate object with `fn_name` in `.text` and its datum in `data_sec`."""
    text = _words(code, order)
    raw_data = _words(data_words, order)
    data_len = len(raw_data)
    data_bytes = b"" if data_type == SHT_NOBITS else raw_data
    symtab, strtab = _symbols([
        ("", 0, 0, STB_LOCAL, STT_SECTION, DATA_SEC) if not data_name
        else (data_name, 0, data_len, STB_LOCAL, STT_OBJECT, DATA_SEC),
        (fn_name, 0, len(text), STB_GLOBAL, STT_FUNC, TEXT),
    ], order)
    text_rel = [(at, rtype, 1) for at, rtype in text_relocs]
    data_rel = [(at, rtype, 2) for at, rtype in data_relocs]
    return _elf([
        (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0, text, 0, 0),
        (data_sec, data_type, data_flags, 0, data_bytes, 0, 0),
        (".symtab", SHT_SYMTAB, 0, 0, symtab, STRTAB, 2),
        (".strtab", SHT_STRTAB, 0, 0, strtab, 0, 0),
        (".rel.text", SHT_REL, 0, 0, _relocations(text_rel, order), SYMTAB, TEXT),
        (f".rel{data_sec}", SHT_REL, 0, 0, _relocations(data_rel, order), SYMTAB, DATA_SEC),
    ], order, sizes={DATA_SEC: data_len} if data_type == SHT_NOBITS else None)


def _patched_target(fn_name: str, fn_vram: int, code: list[int], dest_vram: int,
                    text_relocs: tuple[tuple[int, int], ...], *, annotated: bool = False,
                    order: str = ">") -> match.RomTarget:
    words = list(code)
    relocs = [(at, rtype, dest_vram) for at, rtype in text_relocs]
    for off, rtype, dest in relocs:
        words[off // 4] = match._patch(words[off // 4], rtype, dest)
    return match.RomTarget(fn_name, fn_vram, _words(words, order), relocs if annotated else [],
                           big_endian=(order == ">"))


def _repro_rom() -> tuple[bytearray, list[Segment]]:
    """ROM bytes and code segments matching #312's two discovered overlays and trailing `bin` gaps."""
    rom = bytearray(ROM_SIZE)
    rom[FN1_JTBL_ROM:FN1_JTBL_ROM + 16] = _words([FN1_VRAM + at for at in CASES])
    rom[FN1_FLOAT_ROM:FN1_FLOAT_ROM + 4] = _words([FLOAT_1_5])
    rom[FN1_BSS_ROM:FN1_BSS_ROM + 16] = b"\xDE\xAD\xBE\xEF" * 4  # unrelated ROM bytes where overlay .bss lives in RAM
    rom[FN2_JTBL_ROM:FN2_JTBL_ROM + 16] = _words([FN2_VRAM + at for at in CASES])
    segs = [
        Segment("code_801377C0", OVL1_ROM, OVL1_END, OVL1_VRAM),
        Segment("code_8014E040", OVL2_ROM, OVL2_END, OVL2_VRAM),
    ]
    return rom, segs


def _repro_tails() -> dict[tuple[int, int, int], int]:
    return {
        (OVL1_ROM, OVL1_END, OVL1_VRAM): OVL2_ROM,
        (OVL2_ROM, OVL2_END, OVL2_VRAM): ROM_SIZE,
    }


def _core(rom: bytes, segs: list[Segment], tails: dict[tuple[int, int, int], int] | None = None) -> Core:
    net = object.__new__(Core)
    net._rom_lock = threading.Lock()
    net._roms = {1: _RomData(bytes(rom), segs, _repro_tails() if tails is None else tails, [])}
    return net


def _judge_core(rom: bytes, segs: list[Segment], fn_row: dict, target: match.RomTarget, obj: bytes,
                tails: dict[tuple[int, int, int], int] | None = None):
    net = _core(rom, segs, tails)
    net.is_rom = lambda proj: True
    net.console = lambda proj: SimpleNamespace(link_function=match.link)
    net._rom_target = lambda fn: target
    net.symbols = lambda project_id: SymbolTable([Symbol(fn_row["name"], fn_row["vram"], fn_row["size"], "func")])
    return JudgeMixin._evaluate(net, fn_row, {"id": 1}, obj)


@pytest.mark.parametrize("annotated", [False, True])
@pytest.mark.parametrize("reverse_segs", [False, True])
def test_overlay_bin_tail_jump_table_matches_and_wrong_entry_fails(annotated, reverse_segs):
    """#312: func_801497A8's `.rodata` jump table at 0x8014A640 (ROM 0xD2380) sits in the `{type: bin}` gap
    between `code_801377C0` and `code_8014E040` and must match byte-for-byte regardless of segment order."""
    rom, segs = _repro_rom()
    if reverse_segs:
        segs.reverse()
    relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    target = _patched_target(FN1_NAME, FN1_VRAM, SWITCH_CODE, FN1_JTBL_VRAM, relocs, annotated=annotated)
    rom[FN1_ROM:FN1_ROM + len(target.code)] = target.code
    fn_row = {"name": FN1_NAME, "vram": FN1_VRAM, "size": len(target.code), "rom_offset": FN1_ROM}

    good_obj = _candidate_obj(FN1_NAME, SWITCH_CODE, list(CASES), relocs,
                              [(at, match.R_MIPS_32) for at in ENTRIES])
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, good_obj)
    assert exact, problems

    bad_cases = list(CASES)
    bad_cases[2] = CASES[0]
    bad_obj = _candidate_obj(FN1_NAME, SWITCH_CODE, bad_cases, relocs,
                             [(at, match.R_MIPS_32) for at in ENTRIES])
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, bad_obj)
    assert not exact and any("differs from the ROM" in p for p in problems), problems


@pytest.mark.parametrize("section,flags", [
    (".rodata", SHF_ALLOC),
    (".rdata", SHF_ALLOC),
    (".lit4", SHF_ALLOC | SHF_WRITE | SHF_MIPS_GPREL),
])
def test_overlay_bin_tail_float_constant_is_verified(section, flags):
    """Read-only float constants (`.rodata`, `.rdata`, `.lit4`) in `code_801377C0`'s `bin` tail match when equal
    and fail when different."""
    rom, segs = _repro_rom()
    relocs = ((FLOAT_HI_AT, match.R_MIPS_HI16), (FLOAT_LO_AT, match.R_MIPS_LO16))
    target = _patched_target(FN1_NAME, FN1_VRAM, FLOAT_CODE, FN1_FLOAT_VRAM, relocs, annotated=False)
    rom[FN1_ROM:FN1_ROM + len(target.code)] = target.code
    fn_row = {"name": FN1_NAME, "vram": FN1_VRAM, "size": len(target.code), "rom_offset": FN1_ROM}

    good_obj = _candidate_obj(FN1_NAME, FLOAT_CODE, [FLOAT_1_5], relocs, data_sec=section, data_flags=flags)
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, good_obj)
    assert exact, problems

    bad_obj = _candidate_obj(FN1_NAME, FLOAT_CODE, [FLOAT_2_5], relocs, data_sec=section, data_flags=flags)
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, bad_obj)
    assert not exact and any("differs from the ROM" in p for p in problems), problems


def test_overlay_without_declared_bss_does_not_read_tail_for_bss_or_data():
    """Discovered overlays never declare `.bss`: a non-rodata read (`.bss`/`.data`) in an overlay's trailing `bin`
    gap must return `None` so `static int x = 0` in overlay `.bss` is not compared against unrelated ROM bytes,
    while `.rodata` reads in the same tail still succeed."""
    rom, segs = _repro_rom()
    fn_row = {"name": FN1_NAME, "vram": FN1_VRAM, "size": len(FLAT_LOAD_CODE) * 4, "rom_offset": FN1_ROM}
    net = _core(bytes(rom), segs)
    read = net.reader({"id": 1}, fn_row)

    # Default (non-rodata) read returns None for overlay .bss in the tail; rodata=True returns the tail bytes.
    assert read(FN1_BSS_VRAM, 4) is None
    assert read(FN1_JTBL_VRAM, 16) is None
    assert read(FN1_JTBL_VRAM, 16, rodata=True) == bytes(rom[FN1_JTBL_ROM:FN1_JTBL_ROM + 16])

    # `static int x = 0` compiles into writable `.data` (SHF_WRITE, SHT_PROGBITS) on period MIPS compilers.
    # Even though ROM bytes at FN1_BSS_ROM are 0xDEADBEEF, `.data` does not use the overlay tail, so it matches.
    load_relocs = ((0x00, match.R_MIPS_HI16), (0x04, match.R_MIPS_LO16))
    target = _patched_target(FN1_NAME, FN1_VRAM, FLAT_LOAD_CODE, FN1_BSS_VRAM, load_relocs, annotated=False)
    rom[FN1_ROM:FN1_ROM + len(target.code)] = target.code
    data_obj = _candidate_obj(FN1_NAME, FLAT_LOAD_CODE, [0], load_relocs, data_name="x",
                              data_sec=".data", data_flags=SHF_ALLOC | SHF_WRITE)
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, data_obj)
    assert exact, problems

    # `.bss` (SHT_NOBITS) at the same address also matches cleanly.
    bss_obj = _candidate_obj(FN1_NAME, FLAT_LOAD_CODE, [0], load_relocs, data_name="x",
                             data_sec=".bss", data_flags=SHF_ALLOC | SHF_WRITE, data_type=SHT_NOBITS)
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, bss_obj)
    assert exact, problems

    # Writable `.data` pointer to a known function at an overlay `.bss` address matches cleanly (skipped when read is
    # None, never compared against the 0xDEADBEEF bytes sitting in the ROM tail).
    fn_ptr_obj = _candidate_obj(FN1_NAME, FLAT_LOAD_CODE, [0], load_relocs, [(0x00, match.R_MIPS_32)],
                                data_name="cb", data_sec=".data", data_flags=SHF_ALLOC | SHF_WRITE)
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, fn_ptr_obj)
    assert exact, problems

    # Writable `.data` pointer to own data at an overlay `.bss` address must NOT read 0xDEADBEEF from the ROM tail
    # in `place_pointees` (so it fails to place the pointee just like unbacked memory on main, never placing it at
    # 0xDEADBEEF).
    ptr_text = _words(FLAT_LOAD_CODE)
    ptr_data = _words([0])
    pointee = b"hi\0\0"
    # Section 1: .text, 2: .data (writable pointer), 3: .rodata (pointee string), 4: .symtab, 5: .strtab, 6-7: rels
    symtab, strtab = _symbols([
        ("p", 0, 4, STB_LOCAL, STT_OBJECT, 2),
        ("", 0, 0, STB_LOCAL, STT_SECTION, 3),
        (FN1_NAME, 0, len(ptr_text), STB_GLOBAL, STT_FUNC, 1),
    ])
    ptr_obj = _elf([
        (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0, ptr_text, 0, 0),
        (".data", SHT_PROGBITS, SHF_ALLOC | SHF_WRITE, 0, ptr_data, 0, 0),
        (".rodata", SHT_PROGBITS, SHF_ALLOC, 0, pointee, 0, 0),
        (".symtab", SHT_SYMTAB, 0, 0, symtab, 5, 2),
        (".strtab", SHT_STRTAB, 0, 0, strtab, 0, 0),
        (".rel.text", SHT_REL, 0, 0, _relocations([(0x00, match.R_MIPS_HI16, 1), (0x04, match.R_MIPS_LO16, 1)]), 4, 1),
        (".rel.data", SHT_REL, 0, 0, _relocations([(0x00, match.R_MIPS_32, 2)]), 4, 2),
    ])
    res = match.link(ptr_obj, FN1_NAME, target, SymbolTable([Symbol(FN1_NAME, FN1_VRAM, len(ptr_text), "func")]), read)
    assert not res.exact and any("can't place a pointer" in p for p in res.problems), res.problems
    assert ".rodata" not in res.placements

    # By contrast, a read-only `.rodata` pointer table pointing to a `.rodata` string in the overlay tail DOES follow
    # the pointer in `place_pointees` and verifies both the pointer and the string bytes.
    str_tbl_vram, str_tbl_rom = FN1_FLOAT_VRAM + 0x20, FN1_FLOAT_ROM + 0x20
    str_vram, str_rom = FN1_FLOAT_VRAM + 0x40, FN1_FLOAT_ROM + 0x40
    rom[str_tbl_rom:str_tbl_rom + 4] = _words([str_vram])
    rom[str_rom:str_rom + 4] = pointee
    ro_target = _patched_target(FN1_NAME, FN1_VRAM, FLAT_LOAD_CODE, str_tbl_vram, load_relocs, annotated=False)
    rom[FN1_ROM:FN1_ROM + len(ro_target.code)] = ro_target.code
    ro_symtab, ro_strtab = _symbols([
        ("tbl", 0, 4, STB_LOCAL, STT_OBJECT, 2),
        ("", 0, 0, STB_LOCAL, STT_SECTION, 3),
        (FN1_NAME, 0, len(ptr_text), STB_GLOBAL, STT_FUNC, 1),
    ])
    ro_ptr_obj = _elf([
        (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0, ptr_text, 0, 0),
        (".rodata", SHT_PROGBITS, SHF_ALLOC, 0, _words([0]), 0, 0),
        (".rodata.str1.1", SHT_PROGBITS, SHF_ALLOC, 0, pointee, 0, 0),
        (".symtab", SHT_SYMTAB, 0, 0, ro_symtab, 5, 2),
        (".strtab", SHT_STRTAB, 0, 0, ro_strtab, 0, 0),
        (".rel.text", SHT_REL, 0, 0, _relocations([(0x00, match.R_MIPS_HI16, 1), (0x04, match.R_MIPS_LO16, 1)]), 4, 1),
        (".rel.rodata", SHT_REL, 0, 0, _relocations([(0x00, match.R_MIPS_32, 2)]), 4, 2),
    ])
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, ro_target, ro_ptr_obj)
    assert exact, problems
    rom[str_rom] ^= 0xFF
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, ro_target, ro_ptr_obj)
    assert not exact and any("differs from the ROM" in p for p in problems), problems


def test_last_overlay_bin_tail_before_eof_matches_and_wrong_entry_fails():
    """#312: func_8014E3D0's jump table at 0x801504FC (ROM 0xFD8EC) sits in the final `{type: bin}` gap after
    `code_8014E040` up to EOF."""
    rom, segs = _repro_rom()
    relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    target = _patched_target(FN2_NAME, FN2_VRAM, SWITCH_CODE, FN2_JTBL_VRAM, relocs, annotated=False)
    rom[FN2_ROM:FN2_ROM + len(target.code)] = target.code
    fn_row = {"name": FN2_NAME, "vram": FN2_VRAM, "size": len(target.code), "rom_offset": FN2_ROM}

    good_obj = _candidate_obj(FN2_NAME, SWITCH_CODE, list(CASES), relocs,
                              [(at, match.R_MIPS_32) for at in ENTRIES])
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, good_obj)
    assert exact, problems

    rom[FN2_JTBL_ROM + 4] ^= 0xFF
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, good_obj)
    assert not exact and any("differs from the ROM" in p for p in problems), problems


def test_overlapping_tail_and_mapped_segment_disambiguates_own_jtbl_and_reports_ambiguous_rodata():
    """When an overlay's tail covers an address also mapped by another segment:
    - a switch jump table whose entries jump inside the function itself belongs to the caller's own overlay tail
      even when another overlay maps over that VRAM (and wrong entries still fail);
    - generic `.rodata` (like a float constant) with differing bytes raises in direct `reader(..., rodata=True)`,
      and in the judge turns into a link problem (`exact=False`) instead of crashing `_evaluate`;
    - identical bytes succeed unambiguously;
    - non-rodata reads (`rodata=False`) read the mapped segment cleanly;
    - callers inside the mapped segment still read their own mapped bytes."""
    rom, segs = _repro_rom()
    other_vram = 0x8014A000
    other_size = 0x4000
    other_rom = len(rom)
    rom.extend(struct.pack(">I", 0x3C0FE700) * (other_size // 4))  # distinct foreign bytes
    segs.append(Segment("code_other", other_rom, other_rom + other_size, other_vram))

    relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    float_relocs = ((FLOAT_HI_AT, match.R_MIPS_HI16), (FLOAT_LO_AT, match.R_MIPS_LO16))
    target = _patched_target(FN1_NAME, FN1_VRAM, SWITCH_CODE, FN1_JTBL_VRAM, relocs, annotated=False)
    rom[FN1_ROM:FN1_ROM + len(target.code)] = target.code
    fn_row = {"name": FN1_NAME, "vram": FN1_VRAM, "size": len(target.code), "rom_offset": FN1_ROM}
    good_obj = _candidate_obj(FN1_NAME, SWITCH_CODE, list(CASES), relocs,
                              [(at, match.R_MIPS_32) for at in ENTRIES])

    # 1. Direct generic rodata read with differing bytes raises; caller-owned jump table (`own=True`) selects OVL1's
    #    tail cleanly and matches in the judge, while a wrong jump-table entry still fails.
    net = _core(bytes(rom), segs)
    with pytest.raises(NetworkError, match="multiple ROM overlays"):
        net.reader({"id": 1}, fn_row)(FN1_JTBL_VRAM, 16, rodata=True)
    assert net.reader({"id": 1}, fn_row)(FN1_JTBL_VRAM, 16, rodata=True, own=True) == bytes(
        rom[FN1_JTBL_ROM:FN1_JTBL_ROM + 16])
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, good_obj)
    assert exact, problems
    bad_cases = list(CASES)
    bad_cases[1] = CASES[3]
    bad_obj = _candidate_obj(FN1_NAME, SWITCH_CODE, bad_cases, relocs, [(at, match.R_MIPS_32) for at in ENTRIES])
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, bad_obj)
    assert not exact and any("differs from the ROM" in p for p in problems), problems

    # 2. Real #312 overlap: OVL1's bin tail reaches 0x801736F0, overlapping OVL2 (mapped at 0x8014E040..0x80150030).
    #    A generic `.rodata` float constant at 0x8014E140 with differing bytes raises in direct `reader(..., rodata=True)`
    #    and becomes a link problem (`exact=False`, candidate still returned) in the judge instead of crashing.
    ovl2_addr = OVL2_VRAM + 0x100  # 0x8014E140
    rom[OVL1_ROM + (ovl2_addr - OVL1_VRAM):OVL1_ROM + (ovl2_addr - OVL1_VRAM) + 4] = _words([FLOAT_1_5])
    rom[OVL2_ROM + 0x100:OVL2_ROM + 0x104] = _words([FLOAT_2_5])
    base_segs = segs[:2]
    base_net = _core(bytes(rom), base_segs)
    with pytest.raises(NetworkError, match="multiple ROM overlays"):
        base_net.reader({"id": 1}, fn_row)(ovl2_addr, 4, rodata=True)
    # Non-rodata read ignores OVL1's tail and returns OVL2's mapped bytes cleanly.
    assert base_net.reader({"id": 1}, fn_row)(ovl2_addr, 4) == _words([FLOAT_2_5])

    flt_target = _patched_target(FN1_NAME, FN1_VRAM, FLOAT_CODE, ovl2_addr, float_relocs, annotated=False)
    flt_obj = _candidate_obj(FN1_NAME, FLOAT_CODE, [FLOAT_1_5], float_relocs)
    cand, exact, problems = _judge_core(bytes(rom), base_segs, fn_row | {"size": len(flt_target.code)},
                                        flt_target, flt_obj)
    assert cand is not None and exact is False
    assert any("multiple ROM overlays" in p for p in problems), problems

    # 3. A switch jump table at 0x8014E140 (in OVL1's tail, overlapped by OVL2's code) matches cleanly!
    ovl1_jtbl_at_ovl2 = OVL1_ROM + (ovl2_addr - OVL1_VRAM)
    jtbl_rom = bytearray(rom)
    jtbl_rom[ovl1_jtbl_at_ovl2:ovl1_jtbl_at_ovl2 + 16] = _words([FN1_VRAM + at for at in CASES])
    jtbl_target = _patched_target(FN1_NAME, FN1_VRAM, SWITCH_CODE, ovl2_addr, relocs, annotated=False)
    jtbl_rom[FN1_ROM:FN1_ROM + len(jtbl_target.code)] = jtbl_target.code
    cand, exact, problems = _judge_core(bytes(jtbl_rom), base_segs, fn_row, jtbl_target, good_obj)
    assert cand is not None and exact is True, problems

    # 4. Partial overlap where another mapped segment starts mid-read with differing bytes -> raises in direct reader
    #    and reports a link problem in the judge for generic `.rodata`.
    part_rom = len(rom)
    rom.extend(b"DIFF" * 4)
    part_segs = [*base_segs, Segment("partial", part_rom, part_rom + 16, FN1_FLOAT_VRAM + 2)]
    with pytest.raises(NetworkError, match="multiple ROM overlays"):
        _core(bytes(rom), part_segs).reader({"id": 1}, fn_row)(FN1_FLOAT_VRAM, 4, rodata=True)
    part_target = _patched_target(FN1_NAME, FN1_VRAM, FLOAT_CODE, FN1_FLOAT_VRAM, float_relocs, annotated=False)
    cand, exact, problems = _judge_core(bytes(rom), part_segs, fn_row | {"size": len(part_target.code)},
                                        part_target, flt_obj)
    assert cand is not None and exact is False and any("multiple ROM overlays" in p for p in problems), problems

    # 5. Same bytes at both the tail and the overlapping mapped segment -> unambiguous, succeeds!
    same_rom = bytearray(rom[:other_rom + other_size])
    at_other = other_rom + (FN1_FLOAT_VRAM - other_vram)
    same_rom[at_other:at_other + 4] = same_rom[FN1_FLOAT_ROM:FN1_FLOAT_ROM + 4]
    same_net = _core(bytes(same_rom), segs)
    assert same_net.reader({"id": 1}, fn_row)(FN1_FLOAT_VRAM, 4, rodata=True) == bytes(
        same_rom[FN1_FLOAT_ROM:FN1_FLOAT_ROM + 4])
    cand, exact, problems = _judge_core(bytes(same_rom), segs, fn_row | {"size": len(part_target.code)},
                                        part_target, flt_obj)
    assert cand is not None and exact is True, problems

    # 6. A caller inside `code_other` still reads its own mapped bytes cleanly.
    other_fn = {"name": "other_fn", "vram": other_vram, "size": 4, "rom_offset": other_rom}
    assert net.reader({"id": 1}, other_fn)(FN1_JTBL_VRAM, 4, rodata=True) == struct.pack(">I", 0x3C0FE700)


def test_tail_reader_respects_boundaries_and_never_crosses_segments_or_eof():
    """Tail mapping stops strictly at the next mapped segment in ROM and at EOF, never reads before `seg.vram`,
    and never falls back into another unrelated segment's unmapped `bin` gap."""
    rom, segs = _repro_rom()
    # Sentinel bytes right at the start of code_8014E040 and right before code_801377C0
    rom[OVL1_ROM - 4:OVL1_ROM] = b"PRE!"
    rom[OVL2_ROM - 4:OVL2_ROM] = b"TAIL"
    rom[OVL2_ROM:OVL2_ROM + 4] = b"NEXT"
    rom[ROM_SIZE - 4:ROM_SIZE] = b"END!"

    net = _core(bytes(rom), segs)
    fn1 = {"name": FN1_NAME, "vram": FN1_VRAM, "size": 0x40, "rom_offset": FN1_ROM}
    fn2 = {"name": FN2_NAME, "vram": FN2_VRAM, "size": 0x40, "rom_offset": FN2_ROM}
    read1 = net.reader({"id": 1}, fn1)
    read2 = net.reader({"id": 1}, fn2)

    # Last 4 bytes of ovl1's bin gap are readable for rodata; crossing into ovl2's ROM start is refused.
    ovl1_tail_vram_end = OVL1_VRAM + (OVL2_ROM - OVL1_ROM)
    assert read1(ovl1_tail_vram_end - 4, 4, rodata=True) == b"TAIL"
    assert read1(ovl1_tail_vram_end - 4, 4) is None             # non-rodata never reads the tail
    assert read1(ovl1_tail_vram_end - 2, 4, rodata=True) is None  # straddles into code_8014E040
    assert read1(ovl1_tail_vram_end, 4, rodata=True) is None      # starts at code_8014E040's ROM offset
    assert read1(OVL1_VRAM - 4, 4, rodata=True) is None           # before code_801377C0's start

    # Last 4 bytes of ovl2's bin gap before EOF are readable for rodata; crossing EOF is refused.
    ovl2_eof_vram = OVL2_VRAM + (ROM_SIZE - OVL2_ROM)
    assert read2(ovl2_eof_vram - 4, 4, rodata=True) == b"END!"
    assert read2(ovl2_eof_vram - 4, 4) is None
    assert read2(ovl2_eof_vram - 2, 4, rodata=True) is None
    assert read2(ovl2_eof_vram, 4, rodata=True) is None
    assert read2(OVL2_VRAM - 4, 4, rodata=True) is None

    # fn2 (in code_8014E040) must NOT read code_801377C0's unmapped bin tail (FN1_JTBL_VRAM < OVL2_VRAM).
    assert read2(FN1_JTBL_VRAM, 16, rodata=True) is None

    # A jump table placed past the end of code_801377C0's bin gap still reports "the ROM has no bytes at ...".
    past_vram = ovl1_tail_vram_end + 0x100
    relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    target = _patched_target(FN1_NAME, FN1_VRAM, SWITCH_CODE, past_vram, relocs, annotated=False)
    obj = _candidate_obj(FN1_NAME, SWITCH_CODE, list(CASES), relocs, [(at, match.R_MIPS_32) for at in ENTRIES])
    _, exact, problems = _judge_core(bytes(rom), segs, fn1 | {"size": len(target.code)}, target, obj)
    assert not exact and any("the ROM has no bytes at" in p for p in problems), problems


def test_overlapping_mapped_segment_at_rom_end_blocks_tail():
    """If another mapped segment spans across `seg.rom_end`, there is no unmapped gap after `seg`."""
    rom = b"AAAABBBBCCCCDDDD"
    segs = [
        Segment("a", 0, 8, 0x1000),
        Segment("covering", 4, 16, 0x9000),
    ]
    net = _core(rom, segs, tails={(0, 8, 0x1000): 16})
    fn = {"name": "f", "vram": 0x1000, "size": 4, "rom_offset": 0}
    assert net.reader({"id": 1}, fn)(0x1008, 4, rodata=True) is None


def test_existing_rom_project_with_splat_yaml_maps_overlay_tails_and_protects_main_bss(tmp_path):
    """End-to-end on a real `RomNetwork` project directory (no reimport required):
    - `code_801377C0` and `code_8014E040` read their `{type: bin}` `.rodata` tails via `reader` and `read_data`;
    - `code_801377C0` (no declared `.bss`) still skips overlay `.bss`/`.data` reads instead of comparing tail bytes;
    - `main`, which declares `bss_size` and `{type: bss}`, does NOT extend into its following `{type: bin}`
      asset blob, even for `.rodata`."""
    proj_dir = tmp_path / "overlay-game"
    proj_dir.mkdir()
    rom, ovl_segs = _repro_rom()
    main_rom, main_end, main_vram = 0x1000, 0x2000, 0x80000400
    main_bss_vram = main_vram + (main_end - main_rom)  # 0x80001400
    # Non-zero asset bytes immediately after `main` at ROM 0x2000..0xBF500
    rom[main_end:main_end + 0x100] = b"\xDE\xAD\xBE\xEF" * 0x40

    relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    load_relocs = ((0x00, match.R_MIPS_HI16), (0x04, match.R_MIPS_LO16))
    t1 = _patched_target(FN1_NAME, FN1_VRAM, SWITCH_CODE, FN1_JTBL_VRAM, relocs, annotated=False)
    t2 = _patched_target(FN2_NAME, FN2_VRAM, SWITCH_CODE, FN2_JTBL_VRAM, relocs, annotated=False)
    ovl1_bss_fn_vram, ovl1_bss_fn_rom = OVL1_VRAM + 0x100, OVL1_ROM + 0x100
    t_ovl_bss = _patched_target("func_ovl_bss", ovl1_bss_fn_vram, FLAT_LOAD_CODE, FN1_BSS_VRAM, load_relocs)
    rom[FN1_ROM:FN1_ROM + len(t1.code)] = t1.code
    rom[FN2_ROM:FN2_ROM + len(t2.code)] = t2.code
    rom[ovl1_bss_fn_rom:ovl1_bss_fn_rom + len(t_ovl_bss.code)] = t_ovl_bss.code
    (proj_dir / "rom.z64").write_bytes(bytes(rom))

    splat_cfg = {
        "options": {"platform": "n64", "target_path": "rom.z64"},
        "segments": [
            {"name": "header", "type": "header", "start": 0x0},
            {
                "name": "main",
                "type": "code",
                "start": main_rom,
                "vram": main_vram,
                "bss_size": 0x1000,
                "subsegments": [
                    [main_rom, "c", "main"],
                    {"type": "bss", "vram": main_bss_vram},
                ],
            },
            {"type": "bin", "start": main_end},
            {"name": "code_801377C0", "type": "code", "start": OVL1_ROM, "vram": OVL1_VRAM,
             "subsegments": [[OVL1_ROM, "c", "code_801377C0"]]},
            {"type": "bin", "start": OVL1_END},
            {"name": "code_8014E040", "type": "code", "start": OVL2_ROM, "vram": OVL2_VRAM,
             "subsegments": [[OVL2_ROM, "c", "code_8014E040"]]},
            {"type": "bin", "start": OVL2_END},
            [ROM_SIZE],
        ],
    }
    (proj_dir / "game.yaml").write_text(yaml.safe_dump(splat_cfg, sort_keys=False), encoding="utf-8")

    # Stored config matches an already-imported project: only the 4 classic Segment fields.
    stored_segs = [Segment("main", main_rom, main_end, main_vram), *ovl_segs]
    cfg = {
        "kind": "rom",
        "platform": "n64",
        "big_endian": True,
        "gp": 0,
        "rom": {"file": "rom.z64", "sha1": "0" * 40},
        "segments": [vars(s) for s in stored_segs],
        "compiler": {"toolchain": "gcc-2.7.2-kmc", "flags": [], "timeout": 20},
    }
    net = RomNetwork(tmp_path / "app.db", tmp_path)
    with net.store.tx() as db:
        pid = db.execute("INSERT INTO projects(slug,name,arch,big_endian,root,config) VALUES(?,?,?,?,?,?)",
                         ("game", "Game", "mips", 1, str(proj_dir), json.dumps(cfg))).lastrowid
        db.execute("INSERT INTO context_versions(project_id,version,header,created_at,unit) VALUES(?,1,'',0,'')",
                   (pid,))
        for name, vram, rom_off, unit, target in (
            (FN1_NAME, FN1_VRAM, FN1_ROM, "code_801377C0", t1),
            (FN2_NAME, FN2_VRAM, FN2_ROM, "code_8014E040", t2),
            ("func_ovl_bss", ovl1_bss_fn_vram, ovl1_bss_fn_rom, "code_801377C0", t_ovl_bss),
        ):
            db.execute(
                "INSERT INTO functions(project_id,name,size,n_insns,target,relocs,asm,unit,vram,rom_offset,status) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (pid, name, len(target.code), len(target.code) // 4, target.code, json.dumps(target.to_json()),
                 "", unit, vram, rom_off, "open"))
            db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                       (pid, name, vram, len(target.code), "func"))
        db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                   (pid, "g_main_bss", main_bss_vram + 0x10, 4, "bss"))

    proj = net.project_row("game", sync=False)
    for fn_name in (FN1_NAME, FN2_NAME):
        fn = net._function(fn_name, "game")
        obj = _candidate_obj(fn_name, SWITCH_CODE, list(CASES), relocs, [(at, match.R_MIPS_32) for at in ENTRIES])
        _, exact, problems = net._evaluate(fn, proj, obj)
        assert exact, (fn_name, problems)

    # Overlay with no declared .bss: `static int x = 0` (.data) at overlay .bss address matches cleanly.
    ovl_bss_fn = net._function("func_ovl_bss", "game")
    assert net.reader(proj, ovl_bss_fn)(FN1_BSS_VRAM, 4) is None
    assert net.reader(proj, ovl_bss_fn)(FN1_JTBL_VRAM, 16, rodata=True) == bytes(rom[FN1_JTBL_ROM:FN1_JTBL_ROM + 16])
    ovl_bss_obj = _candidate_obj("func_ovl_bss", FLAT_LOAD_CODE, [0], load_relocs, data_name="x",
                                 data_sec=".data", data_flags=SHF_ALLOC | SHF_WRITE)
    _, exact, problems = net._evaluate(ovl_bss_fn, proj, ovl_bss_obj)
    assert exact, problems

    # `main` has declared .bss, so its reader does NOT read asset bytes past main.rom_end even for `.rodata`.
    main_fn = {"name": "main_fn", "vram": main_vram, "size": 0x10, "rom_offset": main_rom}
    assert net.reader(proj, main_fn)(main_bss_vram + 0x10, 4) is None
    assert net.reader(proj, main_fn)(main_bss_vram + 0x10, 4, rodata=True) is None
    bss_target = _patched_target("main_fn", main_vram, FLAT_LOAD_CODE, main_bss_vram + 0x10, load_relocs)
    bss_obj = _candidate_obj("main_fn", FLAT_LOAD_CODE, [0], load_relocs)
    res = match.link(bss_obj, "main_fn", bss_target, net.symbols(pid), net.reader(proj, main_fn))
    assert res.exact, res.problems

    # `read_data` inspects verified overlay jump tables while refusing overlay `.bss` and `main`'s `.bss`.
    out1 = net.read_data("game", f"0x{FN1_JTBL_VRAM:08X}", 16)
    assert "tail of code_801377C0" in out1 and f"{FN1_VRAM + CASES[0]:08x}" in out1.replace(" ", "").lower()
    out2 = net.read_data("game", f"0x{FN2_JTBL_VRAM:08X}", 16)
    assert "tail of code_8014E040" in out2 and f"{FN2_VRAM + CASES[0]:08x}" in out2.replace(" ", "").lower()
    assert "not in a loaded part" in net.read_data("game", f"0x{FN1_BSS_VRAM:08X}", 16)
    assert "bss" in net.read_data("game", "g_main_bss", 16)
    assert "not in a loaded part" in net.read_data("game", f"0x{main_bss_vram + 0x20:08X}", 16)


@pytest.mark.parametrize("yaml_state", ["missing", "malformed"])
def test_missing_or_unreadable_splat_yaml_returns_empty_tails_and_protects_main_bss(tmp_path, yaml_state):
    """When a splat project has no yaml config on disk (or its yaml is unreadable), `_load_rom_layout` returns `{}`
    rather than falling back to unmapped gaps, so `main`'s `.bss` protection is never lost."""
    proj_dir = tmp_path / f"no-yaml-{yaml_state}"
    proj_dir.mkdir()
    rom, ovl_segs = _repro_rom()
    main_rom, main_end, main_vram = 0x1000, 0x2000, 0x80000400
    main_bss_vram = main_vram + (main_end - main_rom)
    rom[main_end:main_end + 0x40] = b"\xDE\xAD\xBE\xEF" * 0x10
    (proj_dir / "rom.z64").write_bytes(bytes(rom))
    if yaml_state == "malformed":
        (proj_dir / "game.yaml").write_text("segments: [unclosed\n", encoding="utf-8")

    cfg = {
        "kind": "rom",
        "platform": "n64",
        "big_endian": True,
        "gp": 0,
        "rom": {"file": "rom.z64", "sha1": "0" * 40},
        "segments": [vars(Segment("main", main_rom, main_end, main_vram)), *(vars(s) for s in ovl_segs)],
    }
    net = RomNetwork(tmp_path / f"{yaml_state}.db", tmp_path)
    with net.store.tx() as db:
        db.execute("INSERT INTO projects(slug,name,arch,big_endian,root,config) VALUES(?,?,?,?,?,?)",
                   ("game", "Game", "mips", 1, str(proj_dir), json.dumps(cfg)))
    proj = net.project_row("game", sync=False)
    main_fn = {"name": "main_fn", "vram": main_vram, "size": 0x10, "rom_offset": main_rom}
    ovl_fn = {"name": FN1_NAME, "vram": FN1_VRAM, "size": 0x40, "rom_offset": FN1_ROM}
    assert net.reader(proj, main_fn)(main_bss_vram, 4, rodata=True) is None
    assert net.reader(proj, ovl_fn)(FN1_JTBL_VRAM, 16, rodata=True) is None
    assert net._roms[proj["id"]].tails == {}
    assert "not in a loaded part" in net.read_data("game", f"0x{main_bss_vram:08X}", 16)


def test_splat_pad_and_standalone_bss_and_non_splat_gaps_are_not_mapped(tmp_path):
    """A `[end, 'pad']` gap (PS2/PSP flat image), a standalone `type: bss` segment, `.bss`/`sbss` subsegments,
    a `bin` segment at a different VRAM, and a non-splat ELF layout (PS3) must never be read as an overlay `.rodata`
    tail."""
    yaml_path = tmp_path / "game.yaml"
    yaml_path.write_text(yaml.safe_dump({
        "segments": [
            {"name": "cod", "type": "code", "start": 0x0, "vram": 0x100000, "subsegments": [[0x0, "c", "cod"]]},
            [0x1000, "pad"],
            {"name": "with_standalone_bss", "type": "code", "start": 0x2000, "vram": 0x200000,
             "subsegments": [[0x2000, "c", "with_standalone_bss"]]},
            {"name": "bss_only", "type": "bss", "vram": 0x201000},
            {"type": "bin", "start": 0x3000},
            {"name": "other_vram_bin", "type": "code", "start": 0x4000, "vram": 0x300000,
             "subsegments": [[0x4000, "c", "other_vram_bin"]]},
            {"type": "bin", "start": 0x5000, "vram": 0x500000},
            {"name": "dot_bss_sub", "type": "code", "start": 0x5400, "vram": 0x380000,
             "subsegments": [[0x5400, "c", "dot_bss_sub"], [0x5800, ".bss"]]},
            {"type": "bin", "start": 0x5800},
            {"name": "ovl", "type": "code", "start": 0x6000, "vram": 0x400000, "subsegments": [[0x6000, "c", "ovl"]]},
            {"type": "bin", "start": 0x7000},
            [0x9000],
        ]
    }, sort_keys=False), encoding="utf-8")

    tails = split.tail_ends_from_config(yaml_path, 0x9000)
    assert tails == {
        (0x0, 0x1000, 0x100000): 0x1000,     # followed by `pad` -> no tail
        (0x2000, 0x3000, 0x200000): 0x3000,  # followed by standalone `bss` -> no tail
        (0x4000, 0x5000, 0x300000): 0x5000,  # `bin` has a different vram -> no tail
        (0x5400, 0x5800, 0x380000): 0x5800,  # `.bss` subsegment -> no tail
        (0x6000, 0x7000, 0x400000): 0x9000,  # contiguous `bin` tail -> mapped to 0x9000
    }

    # Non-splat layout (PS3 ELF segments with a file alignment gap and no splat.yaml): no tail extension.
    ps3_dir = tmp_path / "ps3-game"
    ps3_dir.mkdir()
    (ps3_dir / "game.elf").write_bytes(b"\x7fELF" + b"\xAB" * 0x2FFC)
    ps3_cfg = {
        "kind": "rom",
        "platform": "ps3",
        "big_endian": True,
        "rom": {"file": "game.elf", "sha1": "1" * 40},
        "segments": [
            vars(Segment("seg0", 0x100, 0x1000, 0x10000)),
            vars(Segment("seg1", 0x2000, 0x3000, 0x20000)),
        ],
    }
    net = RomNetwork(tmp_path / "ps3.db", tmp_path)
    with net.store.tx() as db:
        db.execute("INSERT INTO projects(slug,name,arch,big_endian,root,config) VALUES(?,?,?,?,?,?)",
                   ("ps3", "PS3", "ppc64", 1, str(ps3_dir), json.dumps(ps3_cfg)))
    proj = net.project_row("ps3", sync=False)
    fn = {"name": "f", "vram": 0x10000, "size": 4, "rom_offset": 0x100}
    assert net.reader(proj, fn)(0x10F00, 4, rodata=True) is None  # inside ELF file gap [0x1000, 0x2000) -> unmapped


def _asm_file(fn_name: str, vram: int, rom_off: int, code: bytes) -> str:
    """Format raw big-endian MIPS words as a spimdisasm `.s` file for `split.parse_function`."""
    lines = [f"glabel {fn_name}"]
    for i in range(0, len(code), 4):
        word = int.from_bytes(code[i:i + 4], "big")
        lines.append(f"/* {rom_off + i:X} {vram + i:08X} {word:08X} */  nop")
    lines.append(f"endlabel {fn_name}")
    return "\n".join(lines) + "\n"


def test_export_build_check_uses_splat_yaml_tails_and_agrees_with_judge(tmp_path, monkeypatch, capsys):
    """`build.py check` uses `split.load_tail_ends(splat.yaml)` as the single source of truth for tail bounds
    (never `seg['bss']`, where `export.py` files `main`'s `.bss.s` under overlays, and never duplicating the tail
    rule from `build.json`). When `splat.yaml` is missing or unreadable, tails are disabled cleanly."""
    tree = tmp_path / "exported"
    tree.mkdir()
    rom, _ = _repro_rom()
    main_rom, main_end, main_vram = 0x1000, 0x2000, 0x80000400
    main_bss_vram = 0x80200000  # above code_801377C0 (0x801377C0), so export.py:271 files it under the overlay too
    rom[main_end:main_end + 0x40] = _words([main_vram + at for at in CASES]) * 4

    relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    load_relocs = ((0x00, match.R_MIPS_HI16), (0x04, match.R_MIPS_LO16))
    float_relocs = ((FLOAT_HI_AT, match.R_MIPS_HI16), (FLOAT_LO_AT, match.R_MIPS_LO16))

    # Overlay switch function reading its `.rodata` jump table from the trailing `bin` gap
    t_switch = _patched_target(FN1_NAME, FN1_VRAM, SWITCH_CODE, FN1_JTBL_VRAM, relocs)
    rom[FN1_ROM:FN1_ROM + len(t_switch.code)] = t_switch.code

    # Overlay function accessing `static int x = 0` (.data) in overlay `.bss` (non-zero ROM bytes at FN1_BSS_ROM)
    ovl_bss_name, ovl_bss_vram, ovl_bss_rom = "func_ovl_bss", OVL1_VRAM + 0x100, OVL1_ROM + 0x100
    t_ovl_bss = _patched_target(ovl_bss_name, ovl_bss_vram, FLAT_LOAD_CODE, FN1_BSS_VRAM, load_relocs)
    rom[ovl_bss_rom:ovl_bss_rom + len(t_ovl_bss.code)] = t_ovl_bss.code

    # Overlay function reading a `.rodata` float at OVL2's VRAM (tail overlaps OVL2 with differing bytes)
    overlap_name, overlap_vram, overlap_rom = "func_ovl_overlap", OVL1_VRAM + 0x200, OVL1_ROM + 0x200
    ovl2_addr = OVL2_VRAM + 0x100
    rom[OVL1_ROM + (ovl2_addr - OVL1_VRAM):OVL1_ROM + (ovl2_addr - OVL1_VRAM) + 4] = _words([FLOAT_1_5])
    rom[OVL2_ROM + 0x100:OVL2_ROM + 0x104] = _words([FLOAT_2_5])
    t_overlap = _patched_target(overlap_name, overlap_vram, FLOAT_CODE, ovl2_addr, float_relocs)
    rom[overlap_rom:overlap_rom + len(t_overlap.code)] = t_overlap.code

    # Overlay switch function whose own jump table sits at OVL2's VRAM (tail overlaps OVL2, disambiguated by own=True)
    ovl_jtbl_name, ovl_jtbl_vram, ovl_jtbl_rom = "func_ovl_jtbl_overlap", OVL1_VRAM + 0x300, OVL1_ROM + 0x300
    ovl2_jtbl_addr = OVL2_VRAM + 0x200
    rom[OVL1_ROM + (ovl2_jtbl_addr - OVL1_VRAM):OVL1_ROM + (ovl2_jtbl_addr - OVL1_VRAM) + 16] = _words(
        [ovl_jtbl_vram + at for at in CASES])
    rom[OVL2_ROM + 0x200:OVL2_ROM + 0x210] = b"\x3C\x0F\xE7\x00" * 4
    t_ovl_jtbl = _patched_target(ovl_jtbl_name, ovl_jtbl_vram, SWITCH_CODE, ovl2_jtbl_addr, relocs)
    rom[ovl_jtbl_rom:ovl_jtbl_rom + len(t_ovl_jtbl.code)] = t_ovl_jtbl.code

    # `main` function trying to place a `.rodata` jump table inside `main`'s following `incbin` blob (must fail!)
    main_fn_name = "main_fn"
    main_tail_vram = main_vram + (main_end - main_rom)
    t_main = _patched_target(main_fn_name, main_vram, SWITCH_CODE, main_tail_vram, relocs)
    rom[main_rom:main_rom + len(t_main.code)] = t_main.code

    # A segment with only `bss_vram` (no `bss_size`): must ALSO disable its tail!
    bv_rom, bv_end, bv_vram = 0x5000, 0x6000, 0x80050000
    bv_tail_vram = bv_vram + (bv_end - bv_rom)
    rom[bv_end:bv_end + 16] = _words([bv_vram + at for at in CASES])
    bv_fn_name = "bv_fn"
    t_bv = _patched_target(bv_fn_name, bv_vram, SWITCH_CODE, bv_tail_vram, relocs)
    rom[bv_rom:bv_rom + len(t_bv.code)] = t_bv.code

    (tree / "baserom.z64").write_bytes(bytes(rom))
    main_bss_entry = [{"vram": main_bss_vram, "obj": "build/asm/data/main.bss.o"}]
    build_json = {
        "title": "Test",
        "platform": "n64",
        "image": "baserom.z64",
        "output": "build/game.z64",
        "sha1": hashlib.sha1(rom).hexdigest(),
        "compiler": {"toolchain": "gcc-2.7.2-kmc", "flags": [], "timeout": 20},
        "compiler_ranges": [],
        "gp": 0,
        "big_endian": True,
        "asm_preamble": "",
        "as_flags": [],
        "ld_flags": [],
        "assembly": [],
        "segments": [
            {"name": "main", "kind": "code", "start": main_rom, "end": main_end, "vram": main_vram,
             "bss_vram": None, "bss_size": 0x1000, "pieces": [], "bss": main_bss_entry},
            {"name": "2000", "kind": "raw", "start": main_end, "objects": ["build/asm/bin/2000.o"],
             "stub": "asm/bin/2000.s", "incbin": "assets/2000.bin"},
            {"name": "bv_seg", "kind": "code", "start": bv_rom, "end": bv_end, "vram": bv_vram,
             "bss_vram": bv_tail_vram, "bss_size": 0, "pieces": [], "bss": main_bss_entry},
            {"name": "6000", "kind": "raw", "start": bv_end, "objects": ["build/asm/bin/6000.o"],
             "stub": "asm/bin/6000.s", "incbin": "assets/6000.bin"},
            # Exact export.py:271 layout: overlay loaded below main_bss_vram gets main's .bss.s in seg["bss"]!
            {"name": "code_801377C0", "kind": "code", "start": OVL1_ROM, "end": OVL1_END, "vram": OVL1_VRAM,
             "bss_vram": None, "bss_size": 0, "pieces": [], "bss": main_bss_entry},
            {"name": "D1B20", "kind": "raw", "start": OVL1_END, "objects": ["build/asm/bin/D1B20.o"],
             "stub": "asm/bin/D1B20.s", "incbin": "assets/D1B20.bin"},
            {"name": "code_8014E040", "kind": "code", "start": OVL2_ROM, "end": OVL2_END, "vram": OVL2_VRAM,
             "bss_vram": None, "bss_size": 0, "pieces": [], "bss": main_bss_entry},
            {"name": "FD420", "kind": "raw", "start": OVL2_END, "objects": ["build/asm/bin/FD420.o"],
             "stub": "asm/bin/FD420.s", "incbin": "assets/FD420.bin"},
        ],
        "functions": [
            {"name": FN1_NAME, "seg": "code_801377C0", "vram": FN1_VRAM, "rom": FN1_ROM,
             "asm": f"asm/nonmatchings/code_801377C0/{FN1_NAME}.s"},
            {"name": ovl_bss_name, "seg": "code_801377C0", "vram": ovl_bss_vram, "rom": ovl_bss_rom,
             "asm": f"asm/nonmatchings/code_801377C0/{ovl_bss_name}.s"},
            {"name": overlap_name, "seg": "code_801377C0", "vram": overlap_vram, "rom": overlap_rom,
             "asm": f"asm/nonmatchings/code_801377C0/{overlap_name}.s"},
            {"name": ovl_jtbl_name, "seg": "code_801377C0", "vram": ovl_jtbl_vram, "rom": ovl_jtbl_rom,
             "asm": f"asm/nonmatchings/code_801377C0/{ovl_jtbl_name}.s"},
            {"name": main_fn_name, "seg": "main", "vram": main_vram, "rom": main_rom,
             "asm": f"asm/nonmatchings/main/{main_fn_name}.s"},
            {"name": bv_fn_name, "seg": "bv_seg", "vram": bv_vram, "rom": bv_rom,
             "asm": f"asm/nonmatchings/bv_seg/{bv_fn_name}.s"},
        ],
        "symbols": {},
    }
    (tree / "build.json").write_text(json.dumps(build_json, indent=1), encoding="utf-8")
    splat_yaml = tree / "splat.yaml"
    splat_yaml.write_text(yaml.safe_dump({
        "options": {"platform": "n64", "target_path": "baserom.z64"},
        "segments": [
            {"name": "main", "type": "code", "start": main_rom, "vram": main_vram, "bss_size": 0x1000,
             "subsegments": [[main_rom, "c", "main"]]},
            {"type": "bin", "start": main_end},
            {"name": "bv_seg", "type": "code", "start": bv_rom, "vram": bv_vram,
             "subsegments": [[bv_rom, "c", "bv_seg"], {"type": "bss", "vram": bv_tail_vram}]},
            {"type": "bin", "start": bv_end},
            {"name": "code_801377C0", "type": "code", "start": OVL1_ROM, "vram": OVL1_VRAM,
             "subsegments": [[OVL1_ROM, "c", "code_801377C0"]]},
            {"type": "bin", "start": OVL1_END},
            {"name": "code_8014E040", "type": "code", "start": OVL2_ROM, "vram": OVL2_VRAM,
             "subsegments": [[OVL2_ROM, "c", "code_8014E040"]]},
            {"type": "bin", "start": OVL2_END},
            [ROM_SIZE],
        ],
    }, sort_keys=False), encoding="utf-8")

    for seg_name, fn_name, vram, rom_off, target in (
        ("code_801377C0", FN1_NAME, FN1_VRAM, FN1_ROM, t_switch),
        ("code_801377C0", ovl_bss_name, ovl_bss_vram, ovl_bss_rom, t_ovl_bss),
        ("code_801377C0", overlap_name, overlap_vram, overlap_rom, t_overlap),
        ("code_801377C0", ovl_jtbl_name, ovl_jtbl_vram, ovl_jtbl_rom, t_ovl_jtbl),
        ("main", main_fn_name, main_vram, main_rom, t_main),
        ("bv_seg", bv_fn_name, bv_vram, bv_rom, t_bv),
    ):
        asm_path = tree / "asm" / "nonmatchings" / seg_name / f"{fn_name}.s"
        asm_path.parent.mkdir(parents=True, exist_ok=True)
        asm_path.write_text(_asm_file(fn_name, vram, rom_off, target.code), encoding="utf-8")
        src_path = tree / "src" / seg_name / f"{fn_name}.c"
        src_path.parent.mkdir(parents=True, exist_ok=True)
        src_path.write_text(f"/* {fn_name} */\n", encoding="utf-8")

    build_py = tree / "build.py"
    shutil.copyfile(Path(match.__file__).with_name("export_build.py"), build_py)
    spec = importlib.util.spec_from_file_location("export_build_test", build_py)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    compiled: dict[str, bytes] = {}
    monkeypatch.setattr(mod, "compiler_config", lambda root, cfg: None)
    import decompnet.compiler as compiler_mod
    monkeypatch.setattr(compiler_mod, "compile_source",
                        lambda cfg, header, source, trusted=False: SimpleNamespace(ok=True, obj=compiled["obj"], log=""))

    # 1. Overlay `.rodata` jump table matches despite `seg['bss']` holding main's `.bss.s`!
    compiled["obj"] = _candidate_obj(FN1_NAME, SWITCH_CODE, list(CASES), relocs,
                                     [(at, match.R_MIPS_32) for at in ENTRIES])
    assert mod.check(FN1_NAME) is True
    saved = json.loads((tree / "build.json").read_text(encoding="utf-8"))
    fn1_saved = next(f for f in saved["functions"] if f["name"] == FN1_NAME)
    assert fn1_saved["own"] == {".rodata": FN1_JTBL_VRAM}

    # 2. Mutated jump table entry in the overlay tail is rejected.
    bad_cases = list(CASES)
    bad_cases[1] = CASES[3]
    compiled["obj"] = _candidate_obj(FN1_NAME, SWITCH_CODE, bad_cases, relocs,
                                     [(at, match.R_MIPS_32) for at in ENTRIES])
    assert mod.check(FN1_NAME) is False
    assert "differs from the ROM" in capsys.readouterr().out

    # 3. Overlay `static int x = 0` (.data) in overlay `.bss` matches (tail is `.rodata`-only).
    compiled["obj"] = _candidate_obj(ovl_bss_name, FLAT_LOAD_CODE, [0], load_relocs, data_name="x",
                                     data_sec=".data", data_flags=SHF_ALLOC | SHF_WRITE)
    assert mod.check(ovl_bss_name) is True

    # 4. `main` (with `bss_size`) and `bv_seg` (with `bss_vram`) do NOT read their following `incbin` blobs.
    compiled["obj"] = _candidate_obj(main_fn_name, SWITCH_CODE, list(CASES), relocs,
                                     [(at, match.R_MIPS_32) for at in ENTRIES])
    assert mod.check(main_fn_name) is False
    assert "the ROM has no bytes at" in capsys.readouterr().out

    compiled["obj"] = _candidate_obj(bv_fn_name, SWITCH_CODE, list(CASES), relocs,
                                     [(at, match.R_MIPS_32) for at in ENTRIES])
    assert mod.check(bv_fn_name) is False
    assert "the ROM has no bytes at" in capsys.readouterr().out

    # 5. Overlay switch jump table at OVL2's VRAM matches cleanly via its own tail; generic float constant fails
    #    cleanly with "multiple ROM overlays".
    compiled["obj"] = _candidate_obj(ovl_jtbl_name, SWITCH_CODE, list(CASES), relocs,
                                     [(at, match.R_MIPS_32) for at in ENTRIES])
    assert mod.check(ovl_jtbl_name) is True
    compiled["obj"] = _candidate_obj(overlap_name, FLOAT_CODE, [FLOAT_1_5], float_relocs)
    assert mod.check(overlap_name) is False
    assert "multiple ROM overlays" in capsys.readouterr().out

    # 6. Missing or unreadable `splat.yaml` uses the same single-source-of-truth rule as Core (empty tails).
    splat_yaml.unlink()
    compiled["obj"] = _candidate_obj(FN1_NAME, SWITCH_CODE, list(CASES), relocs,
                                     [(at, match.R_MIPS_32) for at in ENTRIES])
    assert mod.check(FN1_NAME) is False
    assert "the ROM has no bytes at" in capsys.readouterr().out


def test_ambiguous_overlay_data_returns_score_diff_and_keeps_tools_working(tmp_path, monkeypatch):
    """When `verify_data` hits a genuinely ambiguous multi-overlay address (e.g. a non-jump-table float constant in
    an overlay's tail overlapped by another mapped segment with differing bytes):
    - `compile_and_diff` (`attempt`) returns the instruction score, disassembly diff, diagnostic note, and records
      the attempt (counting toward the move-on limit) both when instructions differ and when all instructions match;
    - it never produces a false 100% match;
    - `search_flags`, `_judge_with`, and `test_compilers` all keep working without crashing;
    - meanwhile, a switch jump table at the same overlapped VRAM (0x8014E140) disambiguates cleanly and matches."""
    proj_dir = tmp_path / "ambig-game"
    proj_dir.mkdir()
    rom, ovl_segs = _repro_rom()

    relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    float_relocs = ((FLOAT_HI_AT, match.R_MIPS_HI16), (FLOAT_LO_AT, match.R_MIPS_LO16))

    # Ambiguous float constant at 0x8014E140 (OVL1's tail has 1.5f; OVL2 mapped there has 2.5f).
    ovl2_flt_vram = OVL2_VRAM + 0x100  # 0x8014E140
    rom[OVL1_ROM + (ovl2_flt_vram - OVL1_VRAM):OVL1_ROM + (ovl2_flt_vram - OVL1_VRAM) + 4] = _words([FLOAT_1_5])
    rom[OVL2_ROM + 0x100:OVL2_ROM + 0x104] = _words([FLOAT_2_5])
    ambig_vram, ambig_rom = OVL1_VRAM + 0x40, OVL1_ROM + 0x40
    t_ambig = _patched_target("func_ambig", ambig_vram, FLOAT_CODE, ovl2_flt_vram, float_relocs, annotated=True)
    rom[ambig_rom:ambig_rom + len(t_ambig.code)] = t_ambig.code

    # Overlapped jump table at 0x8014E240 (OVL1's tail has func_jtbl_overlap's table; OVL2 mapped there has code).
    ovl2_jtbl_vram = OVL2_VRAM + 0x200
    jtbl_vram, jtbl_rom = OVL1_VRAM + 0x100, OVL1_ROM + 0x100
    rom[OVL1_ROM + (ovl2_jtbl_vram - OVL1_VRAM):OVL1_ROM + (ovl2_jtbl_vram - OVL1_VRAM) + 16] = _words(
        [jtbl_vram + at for at in CASES])
    rom[OVL2_ROM + 0x200:OVL2_ROM + 0x210] = b"\x3C\x0F\xE7\x00" * 4
    t_jtbl = _patched_target("func_jtbl_overlap", jtbl_vram, SWITCH_CODE, ovl2_jtbl_vram, relocs)
    rom[jtbl_rom:jtbl_rom + len(t_jtbl.code)] = t_jtbl.code

    # Simple matched function in OVL2 for `test_compilers` to evaluate alongside `func_ambig`.
    simple_code = [0x24020001, 0x03E00008, 0x00000000]  # addiu $v0, $zero, 1; jr $ra; nop
    good_vram, good_rom = OVL2_VRAM, OVL2_ROM
    t_good = match.RomTarget("func_good", good_vram, _words(simple_code), [])
    rom[good_rom:good_rom + len(t_good.code)] = t_good.code

    (proj_dir / "rom.z64").write_bytes(bytes(rom))
    (proj_dir / "game.yaml").write_text(yaml.safe_dump({
        "options": {"platform": "n64", "target_path": "rom.z64"},
        "segments": [
            {"name": "code_801377C0", "type": "code", "start": OVL1_ROM, "vram": OVL1_VRAM,
             "subsegments": [[OVL1_ROM, "c", "code_801377C0"]]},
            {"type": "bin", "start": OVL1_END},
            {"name": "code_8014E040", "type": "code", "start": OVL2_ROM, "vram": OVL2_VRAM,
             "subsegments": [[OVL2_ROM, "c", "code_8014E040"]]},
            {"type": "bin", "start": OVL2_END},
            [ROM_SIZE],
        ],
    }, sort_keys=False), encoding="utf-8")

    cfg = {
        "kind": "rom",
        "platform": "n64",
        "big_endian": True,
        "gp": 0,
        "rom": {"file": "rom.z64", "sha1": "0" * 40},
        "segments": [vars(s) for s in ovl_segs],
        "compiler": {"toolchain": "gcc-2.7.2-kmc", "flags": ["-O2", "-G0"], "timeout": 20},
    }
    net = RomNetwork(tmp_path / "app.db", tmp_path)
    with net.store.tx() as db:
        pid = db.execute("INSERT INTO projects(slug,name,arch,big_endian,root,config) VALUES(?,?,?,?,?,?)",
                         ("game", "Game", "mips", 1, str(proj_dir), json.dumps(cfg))).lastrowid
        db.execute("INSERT INTO context_versions(project_id,version,header,created_at,unit) VALUES(?,1,'',0,'')",
                   (pid,))
        for name, vram, rom_off, unit, target in (
            ("func_ambig", ambig_vram, ambig_rom, "code_801377C0", t_ambig),
            ("func_jtbl_overlap", jtbl_vram, jtbl_rom, "code_801377C0", t_jtbl),
            ("func_good", good_vram, good_rom, "code_8014E040", t_good),
        ):
            db.execute(
                "INSERT INTO functions(project_id,name,size,n_insns,target,relocs,asm,unit,vram,rom_offset,status) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (pid, name, len(target.code), len(target.code) // 4, target.code, json.dumps(target.to_json()),
                 f"glabel {name}\nendlabel {name}", unit, vram, rom_off, "open"))
            db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                       (pid, name, vram, len(target.code), "func"))

    wrong_float_code = [0x3C010000, 0xC4220000, 0x03E00008, 0x00000000]  # lwc1 $f2 instead of $f0
    obj_by_source = {
        "ambig_wrong": _candidate_obj("func_ambig", wrong_float_code, [FLOAT_1_5], float_relocs),
        "ambig_exact_insns": _candidate_obj("func_ambig", FLOAT_CODE, [FLOAT_1_5], float_relocs),
        "jtbl_wrong_insn": _candidate_obj("func_jtbl_overlap", [SWITCH_CODE[0], *SWITCH_CODE[1:-1], 0x24020099],
                                          list(CASES), relocs, [(at, match.R_MIPS_32) for at in ENTRIES]),
        "jtbl_match": _candidate_obj("func_jtbl_overlap", SWITCH_CODE, list(CASES), relocs,
                                     [(at, match.R_MIPS_32) for at in ENTRIES]),
        "good_match": _candidate_obj("func_good", simple_code, [0], ()),
    }

    import decompnet.compiler as compiler_mod
    import decompnet.project as project_mod
    import decompnet.seeds as seeds_mod
    import decompnet.toolchains as toolchains_mod

    monkeypatch.setattr(project_mod, "compiler_config", lambda root, c: SimpleNamespace(toolchain=c["compiler"]["toolchain"]))

    def fake_compile(cc, header, source, trusted=False):
        for key, obj in obj_by_source.items():
            if key in source:
                return SimpleNamespace(ok=True, obj=obj, log="", language="c")
        return SimpleNamespace(ok=False, obj=b"", log="compile error", language="c")

    monkeypatch.setattr(compiler_mod, "compile_source", fake_compile)
    monkeypatch.setattr(net, "_compile", lambda proj, header, source, fn=None: fake_compile(None, header, source))

    agent, _ = net.local_agent("tester")
    proj = net.project_row("game", sync=False)

    # 1. `compile_and_diff` with wrong instructions on `func_ambig`: returns score + diff + diagnostic and records attempt.
    res1 = net.attempt(agent, "func_ambig", "/* ambig_wrong */", "game")
    assert res1["matched"] is False
    assert res1["score"] is not None and res1["score"] > 1
    assert "multiple ROM overlays" in res1["text"]
    fn_ambig = net._function("func_ambig", "game")
    assert net.stall_status(fn_ambig["id"], agent.id)["compiles"] == 1

    # 2. `compile_and_diff` with matching instructions on `func_ambig`: NEVER falsely matches, score=1, records attempt.
    res2 = net.attempt(agent, "func_ambig", "/* ambig_exact_insns */", "game")
    assert res2["matched"] is False
    assert res2["score"] == 1
    assert "NOT A MATCH YET" in res2["text"] and "multiple ROM overlays" in res2["text"]
    assert net._function("func_ambig", "game")["status"] == "open"
    assert net.stall_status(fn_ambig["id"], agent.id)["compiles"] == 2

    # 3. `_judge_with` never reports matched=True or 100.0% when data verification fails.
    matched, diff, _ = net._judge_with(proj, fn_ambig, "gcc-2.7.2-kmc", ["-O2", "-G0"], "/* ambig_exact_insns */")
    assert matched is False and diff is not None and diff.score == 1 and diff.percent < 100.0

    # 4. `search_flags` keeps running across every variant without raising.
    flags_out = net.search_flags(agent, "game", "func_ambig", source="/* ambig_exact_insns */")
    assert "func_ambig" in flags_out and "MATCHES" not in flags_out

    # 5. `test_compilers` keeps running for the whole project when `func_ambig` is in the sample.
    monkeypatch.setattr(toolchains_mod, "installed", lambda tid: {"id": tid})
    monkeypatch.setattr(seeds_mod, "available", lambda: True)
    monkeypatch.setattr(
        seeds_mod, "generate_from_asm",
        lambda asm, name, tc, hdr, data_asm=None, valid=False: (
            "/* ambig_exact_insns */" if name == "func_ambig"
            else "/* good_match */" if name == "func_good"
            else ""
        ),
    )
    counts = net.test_compilers("game", ["gcc-2.7.2-kmc", "ido-5.3"], sample=24, log=lambda *_: None)
    assert counts == {"gcc-2.7.2-kmc": 1, "ido-5.3": 1}

    # 6. Meanwhile `func_jtbl_overlap` (jump table in OVL1's own tail overlapped by OVL2) works end to end:
    #    wrong instructions return score + diff, and matching code matches cleanly!
    net.release(agent, "func_ambig", "moving on", "game")
    r_bad = net.attempt(agent, "func_jtbl_overlap", "/* jtbl_wrong_insn */", "game")
    assert r_bad["matched"] is False and r_bad["score"] and "multiple ROM overlays" not in r_bad["text"]
    r_ok = net.attempt(agent, "func_jtbl_overlap", "/* jtbl_match */", "game")
    assert r_ok["matched"] is True and r_ok["score"] == 0


def test_read_data_protects_main_bss_overlay_bss_and_bss_array_offsets(tmp_path):
    """`read_data` must never show unrelated ROM bytes for `.bss`:
    - unlabelled `.bss` in `main` (even when an earlier overlay has a multi-MB bin tail spanning across `main`);
    - unlabelled `.bss` in an overlay with no declared `bss_size` (both referenced via `lw` and unreferenced);
    - an offset inside a `.bss` array past its first byte (both in `main` and in an overlay's tail range);
    while still showing verified trailing switch jump tables clamped to their valid entries."""
    proj_dir = tmp_path / "bss-read-data"
    proj_dir.mkdir()

    rom_size = 0x300000
    rom = bytearray(rom_size)
    # Fill ROM with non-zero sentinel bytes so any accidental tail read would expose garbage.
    rom[:] = b"\xDE\xAD\xBE\xEF" * (rom_size // 4)

    # Layout reproducing real N64 games:
    #   code_80180764: low-RAM overlay with a ~2.8 MB bin gap whose projected VRAM runs past `main` and `main`'s .bss
    #   main:          resident segment at 0x80246000..0x80248000, with .bss at 0x80248000..0x80258000
    #   code_80378800: high-RAM overlay with NO declared .bss and a trailing bin gap containing a jump table + .bss
    main_rom, main_end, main_vram = 0x1000, 0x3000, 0x80246000
    main_bss_vram, main_bss_size = 0x80248000, 0x10000

    ovl_hi_rom, ovl_hi_end, ovl_hi_vram = 0x10000, 0x11000, 0x80378800
    ovl_lo_rom, ovl_lo_end, ovl_lo_vram = 0x20000, 0x21000, 0x80180764  # bin gap 0x21000..0x300000 (~2.8 MB!)

    # Function in code_80378800 with a switch jump table using the `addu $t1, $t0, $a0; lw $v0, lo($t1); jr $v0` form.
    # lui $t0, hi; addu $t1, $t0, $a0; lw $v0, lo($t1); jr $v0; nop; ..., then 4 case bodies.
    alt_switch = [
        0x3C080000, 0x01044821, 0x8D220000, 0x00400008, 0x00000000, 0x00000000, 0x00000000, 0x00000000,
        *SWITCH_CODE[8:],
    ]
    fn_jtbl_vram, fn_jtbl_rom = ovl_hi_vram + 0x40, ovl_hi_rom + 0x40
    jtbl_vram = ovl_hi_vram + 0x1100  # 0x80379900, in code_80378800's tail
    jtbl_rom = ovl_hi_rom + (jtbl_vram - ovl_hi_vram)
    rom[jtbl_rom:jtbl_rom + 16] = _words([fn_jtbl_vram + at for at in CASES])
    # Immediately after the 16-byte jump table sits unrelated 0xDEADBEEF bytes (must NOT leak on default length=64).
    t_jtbl = _patched_target("func_80378840", fn_jtbl_vram, alt_switch, jtbl_vram,
                             ((0x00, match.R_MIPS_HI16), (0x08, match.R_MIPS_LO16)))
    rom[fn_jtbl_rom:fn_jtbl_rom + len(t_jtbl.code)] = t_jtbl.code

    # Function in code_80378800 loading an unlabelled overlay .bss variable at 0x8037A000.
    ovl_bss_loaded_vram = ovl_hi_vram + 0x1800  # 0x8037A000
    ovl_bss_unreferenced_vram = ovl_hi_vram + 0x2800  # 0x8037B000
    fn_bss_vram, fn_bss_rom = ovl_hi_vram + 0x200, ovl_hi_rom + 0x200
    t_bss = _patched_target("func_80378A00", fn_bss_vram, FLAT_LOAD_CODE, ovl_bss_loaded_vram,
                            ((0x00, match.R_MIPS_HI16), (0x04, match.R_MIPS_LO16)))
    rom[fn_bss_rom:fn_bss_rom + len(t_bss.code)] = t_bss.code

    (proj_dir / "rom.z64").write_bytes(bytes(rom))
    (proj_dir / "game.yaml").write_text(yaml.safe_dump({
        "options": {"platform": "n64", "target_path": "rom.z64"},
        "segments": [
            {"name": "header", "type": "header", "start": 0x0},
            {"name": "main", "type": "code", "start": main_rom, "vram": main_vram, "bss_size": main_bss_size,
             "subsegments": [[main_rom, "c", "main"], {"type": "bss", "vram": main_bss_vram}]},
            {"type": "bin", "start": main_end},
            {"name": "code_80378800", "type": "code", "start": ovl_hi_rom, "vram": ovl_hi_vram,
             "subsegments": [[ovl_hi_rom, "c", "code_80378800"]]},
            {"type": "bin", "start": ovl_hi_end},
            {"name": "code_80180764", "type": "code", "start": ovl_lo_rom, "vram": ovl_lo_vram,
             "subsegments": [[ovl_lo_rom, "c", "code_80180764"]]},
            {"type": "bin", "start": ovl_lo_end},
            [rom_size],
        ],
    }, sort_keys=False), encoding="utf-8")

    segs = [
        Segment("main", main_rom, main_end, main_vram),
        Segment("code_80378800", ovl_hi_rom, ovl_hi_end, ovl_hi_vram),
        Segment("code_80180764", ovl_lo_rom, ovl_lo_end, ovl_lo_vram),
    ]
    cfg = {
        "kind": "rom",
        "platform": "n64",
        "big_endian": True,
        "gp": 0,
        "rom": {"file": "rom.z64", "sha1": "0" * 40},
        "segments": [vars(s) for s in segs],
        "compiler": {"toolchain": "gcc-2.7.2-kmc", "flags": [], "timeout": 20},
    }
    net = RomNetwork(tmp_path / "bss.db", tmp_path)
    with net.store.tx() as db:
        pid = db.execute("INSERT INTO projects(slug,name,arch,big_endian,root,config) VALUES(?,?,?,?,?,?)",
                         ("game", "Game", "mips", 1, str(proj_dir), json.dumps(cfg))).lastrowid
        db.execute("INSERT INTO context_versions(project_id,version,header,created_at,unit) VALUES(?,1,'',0,'')",
                   (pid,))
        for name, vram, rom_off, unit, target in (
            ("func_80378840", fn_jtbl_vram, fn_jtbl_rom, "code_80378800", t_jtbl),
            ("func_80378A00", fn_bss_vram, fn_bss_rom, "code_80378800", t_bss),
        ):
            db.execute(
                "INSERT INTO functions(project_id,name,size,n_insns,target,relocs,asm,unit,vram,rom_offset,status) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (pid, name, len(target.code), len(target.code) // 4, target.code, json.dumps(target.to_json()),
                 "", unit, vram, rom_off, "open"))
            db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                       (pid, name, vram, len(target.code), "func"))
        # `.bss` array in `main` and a `.bss` array inside `code_80378800`'s tail range
        db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                   (pid, "g_main_array", main_bss_vram + 0x100, 0x100, "bss"))
        db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                   (pid, "g_ovl_array", ovl_hi_vram + 0x3800, 0x80, "bss"))

    # 1. Unlabelled `.bss` in `main` (covered by `code_80180764`'s 2.8 MB tail) must NOT return tail bytes!
    out = net.read_data("game", f"0x{main_bss_vram + 0x1000:08X}", 16)
    assert "not in a loaded part" in out and "tail of" not in out and "de ad" not in out.lower()

    # 2. Offset inside `main`'s `.bss` array past its first byte reports `.bss`, never tail bytes!
    out = net.read_data("game", f"0x{main_bss_vram + 0x120:08X}", 16)
    assert "g_main_array+0x20" in out and "uninitialized data (.bss)" in out and "tail of" not in out

    # 3. Unlabelled overlay `.bss` in `code_80378800` (both loaded via `lw` and unreferenced) must NOT return tail bytes!
    for addr in (ovl_bss_loaded_vram, ovl_bss_unreferenced_vram):
        out = net.read_data("game", f"0x{addr:08X}", 16)
        assert "not in a loaded part" in out and "tail of" not in out and "de ad" not in out.lower()

    # 4. Offset inside an overlay `.bss` array reports `.bss`, never tail bytes!
    out = net.read_data("game", f"0x{ovl_hi_vram + 0x3820:08X}", 16)
    assert "g_ovl_array+0x20" in out and "uninitialized data (.bss)" in out and "tail of" not in out

    # 5. Verified trailing jump table in `code_80378800` still works (and clamps cleanly on default length=64 so
    #    unrelated 0xDEADBEEF bytes right after the 16-byte jump table never leak!).
    out = net.read_data("game", f"0x{jtbl_vram:08X}", 64)
    assert "tail of code_80378800" in out
    assert f"{fn_jtbl_vram + CASES[0]:08x}" in out.replace(" ", "").lower()
    assert f"{fn_jtbl_vram + CASES[3]:08x}" in out.replace(" ", "").lower()
    assert "deadbeef" not in out.replace(" ", "").lower()

    # 6. Mid-table read inside the same jump table also works.
    mid = net.read_data("game", f"0x{jtbl_vram + 8:08X}", 16)
    assert "tail of code_80378800" in mid
    assert f"{fn_jtbl_vram + CASES[2]:08x}" in mid.replace(" ", "").lower()
    assert "deadbeef" not in mid.replace(" ", "").lower()


def test_match_link_requires_rodata_aware_reader():
    """`match.link` passes `rodata` and `own` directly to the reader without an `inspect.signature` fallback."""
    relocs = ((FLOAT_HI_AT, match.R_MIPS_HI16), (FLOAT_LO_AT, match.R_MIPS_LO16))
    target = _patched_target(FN1_NAME, FN1_VRAM, FLOAT_CODE, FN1_FLOAT_VRAM, relocs)
    obj = _candidate_obj(FN1_NAME, FLOAT_CODE, [FLOAT_1_5], relocs)
    syms = SymbolTable([Symbol(FN1_NAME, FN1_VRAM, len(target.code), "func")])
    with pytest.raises(TypeError):
        match.link(obj, FN1_NAME, target, syms, lambda addr, n: None)


def test_concurrent_cold_cache_first_reads_never_accept_wrong_tail_constant(tmp_path, monkeypatch):
    """Concurrent first compiles on a cold ROM cache must wait for `splat.yaml` parsing to finish before reading
    tail data, so no thread ever sees empty tails and skips `verify_data` on a wrong constant in an overlay tail."""
    proj_dir = tmp_path / "concurrent-cold"
    proj_dir.mkdir()
    rom, ovl_segs = _repro_rom()
    main_rom, main_end, main_vram = 0x1000, 0x2000, 0x80000400
    main_bss_vram = main_vram + (main_end - main_rom)
    rom[main_end:main_end + 0x40] = b"\xDE\xAD\xBE\xEF" * 0x10

    float_relocs = ((FLOAT_HI_AT, match.R_MIPS_HI16), (FLOAT_LO_AT, match.R_MIPS_LO16))
    flt_target = _patched_target(FN1_NAME, FN1_VRAM, FLOAT_CODE, FN1_FLOAT_VRAM, float_relocs, annotated=False)
    rom[FN1_ROM:FN1_ROM + len(flt_target.code)] = flt_target.code
    jtbl_relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    jtbl_target = _patched_target(FN2_NAME, FN2_VRAM, SWITCH_CODE, FN2_JTBL_VRAM, jtbl_relocs, annotated=False)
    rom[FN2_ROM:FN2_ROM + len(jtbl_target.code)] = jtbl_target.code
    (proj_dir / "rom.z64").write_bytes(bytes(rom))

    # Realistic >2 KB splat.yaml with many segments so YAML parsing takes measurable time on cold loads.
    yaml_segments: list[object] = [
        {"name": "header", "type": "header", "start": 0x0},
        {
            "name": "main",
            "type": "code",
            "start": main_rom,
            "vram": main_vram,
            "bss_size": 0x1000,
            "subsegments": [
                [main_rom, "c", "main"],
                {"type": "bss", "vram": main_bss_vram},
            ],
        },
        {"type": "bin", "start": main_end},
    ]
    for i in range(40):
        yaml_segments.append({"name": f"asset_{i:02d}", "type": "bin", "start": main_end + 0x100 * (i + 1)})
    yaml_segments.extend([
        {"name": "code_801377C0", "type": "code", "start": OVL1_ROM, "vram": OVL1_VRAM,
         "subsegments": [[OVL1_ROM, "c", "code_801377C0"]]},
        {"type": "bin", "start": OVL1_END},
        {"name": "code_8014E040", "type": "code", "start": OVL2_ROM, "vram": OVL2_VRAM,
         "subsegments": [[OVL2_ROM, "c", "code_8014E040"]]},
        {"type": "bin", "start": OVL2_END},
        [ROM_SIZE],
    ])
    yaml_text = yaml.safe_dump({"options": {"platform": "n64", "target_path": "rom.z64"}, "segments": yaml_segments},
                               sort_keys=False)
    assert len(yaml_text) > 2048
    (proj_dir / "game.yaml").write_text(yaml_text, encoding="utf-8")

    cfg = {
        "kind": "rom",
        "platform": "n64",
        "big_endian": True,
        "gp": 0,
        "rom": {"file": "rom.z64", "sha1": "0" * 40},
        "segments": [vars(Segment("main", main_rom, main_end, main_vram)), *(vars(s) for s in ovl_segs)],
        "compiler": {"toolchain": "gcc-2.7.2-kmc", "flags": [], "timeout": 20},
    }
    net = RomNetwork(tmp_path / "cold.db", tmp_path)
    with net.store.tx() as db:
        pid = db.execute("INSERT INTO projects(slug,name,arch,big_endian,root,config) VALUES(?,?,?,?,?,?)",
                         ("game", "Game", "mips", 1, str(proj_dir), json.dumps(cfg))).lastrowid
        db.execute("INSERT INTO context_versions(project_id,version,header,created_at,unit) VALUES(?,1,'',0,'')",
                   (pid,))
        for name, vram, rom_off, unit, target in (
            (FN1_NAME, FN1_VRAM, FN1_ROM, "code_801377C0", flt_target),
            (FN2_NAME, FN2_VRAM, FN2_ROM, "code_8014E040", jtbl_target),
        ):
            db.execute(
                "INSERT INTO functions(project_id,name,size,n_insns,target,relocs,asm,unit,vram,rom_offset,status) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (pid, name, len(target.code), len(target.code) // 4, target.code, json.dumps(target.to_json()),
                 "", unit, vram, rom_off, "open"))
            db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                       (pid, name, vram, len(target.code), "func"))

    proj = net.project_row("game", sync=False)
    fn = net._function(FN1_NAME, "game")
    wrong_obj = _candidate_obj(FN1_NAME, FLOAT_CODE, [FLOAT_2_5], float_relocs)
    good_obj = _candidate_obj(FN1_NAME, FLOAT_CODE, [FLOAT_1_5], float_relocs)

    # 1. Deterministic race window: stall the first thread inside `_load_rom_layout` so all 5 peer threads hit
    #    `_rom_data` mid-parse. Every thread must wait for the single parse and reject `2.5` vs `1.5`.
    orig_load = Core._load_rom_layout
    load_calls = 0

    def slow_load(root, rom_size, project_cfg):
        nonlocal load_calls
        load_calls += 1
        time.sleep(0.03)
        return orig_load(root, rom_size, project_cfg)

    monkeypatch.setattr(net, "_load_rom_layout", slow_load)
    barrier = threading.Barrier(6)

    def eval_wrong(_):
        barrier.wait()
        return net._evaluate(fn, proj, wrong_obj)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(eval_wrong, range(6)))

    assert load_calls == 1
    assert all(not exact and any("differs from the ROM" in p for p in problems) for _, exact, problems in results)
    monkeypatch.setattr(net, "_load_rom_layout", orig_load)

    # 2. Repeated unpatched cold-cache rounds (6 threads starting together via a barrier): 0 false accepts across
    #    all rounds, and matching `1.5` plus `read_data` on the cold cache always see the complete tail/bss layout.
    false_accepts = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for _ in range(20):
            net._clear_rom_cache(pid)
            round_barrier = threading.Barrier(6)

            def run_round(_, b=round_barrier):
                b.wait()
                return net._evaluate(fn, proj, wrong_obj)

            for _, exact, problems in pool.map(run_round, range(6)):
                if exact or not any("differs from the ROM" in p for p in problems):
                    false_accepts += 1
    assert false_accepts == 0

    # Concurrent cold-cache `_evaluate` (good 1.5f) and `read_data` (tail jump table + main .bss protection).
    net._clear_rom_cache(pid)
    mixed_barrier = threading.Barrier(6)

    def run_mixed(i):
        mixed_barrier.wait()
        if i < 2:
            _, exact, problems = net._evaluate(fn, proj, good_obj)
            return ("good", exact, problems)
        if i < 4:
            _, exact, problems = net._evaluate(fn, proj, wrong_obj)
            return ("wrong", exact, problems)
        if i == 4:
            return ("jtbl", net.read_data("game", f"0x{FN2_JTBL_VRAM:08X}", 16))
        return ("bss", net.read_data("game", f"0x{main_bss_vram + 0x10:08X}", 16))

    with ThreadPoolExecutor(max_workers=6) as pool:
        mixed = list(pool.map(run_mixed, range(6)))

    for item in mixed:
        if item[0] == "good":
            assert item[1] is True, item[2]
        elif item[0] == "wrong":
            assert item[1] is False and any("differs from the ROM" in p for p in item[2]), item[2]
        elif item[0] == "jtbl":
            assert "tail of code_8014E040" in item[1]
        else:
            assert "not in a loaded part" in item[1] and "tail of" not in item[1]
