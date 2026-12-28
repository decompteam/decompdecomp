"""#312: an overlay's unsplit `.rodata` sits in the `{type: bin}` gap right after its code segment.

Discovered N64 overlays (`consoles/n64/code.py`) end at their last return and put `{type: bin, start: end}` right
after them so splat does not disassemble `.rodata`/`.data` as code. Their `.rodata` (switch jump tables, float
constants) lives in that trailing `bin` gap at the same `rom_offset - vram` mapping as the overlay's functions.

The reader must map a function's own overlay tail inside that `bin` gap (taking priority over an unrelated overlay
whose VRAM happens to overlap that tail), while never crossing into the next mapped segment, past EOF, before the
segment's start, or into declared `.bss` / `pad` / non-splat gaps.

These objects are assembled here word by word so every test runs offline without external compilers.
"""

import json
import struct
from types import SimpleNamespace

import pytest
import yaml

from decompnet.app.engine import RomNetwork
from decompnet.app.engine.core import Core
from decompnet.app.engine.judging import JudgeMixin
from decompnet.rom import match, split
from decompnet.rom.split import Segment
from decompnet.rom.symbols import Symbol, SymbolTable

# Hand-built MIPS ELF constants (same layout as tests/test_rom_jump_table.py)
ELF_HEADER_BYTES, SECTION_HEADER_BYTES, SYMBOL_BYTES, RELOCATION_BYTES = 52, 40, 16, 8
SHT_PROGBITS, SHT_SYMTAB, SHT_STRTAB, SHT_REL = 1, 2, 3, 9
SHF_ALLOC, SHF_EXECINSTR = 2, 4
STB_LOCAL, STB_GLOBAL = 0, 1
STT_OBJECT, STT_FUNC, STT_SECTION = 1, 2, 3

TEXT, RODATA, SYMTAB, STRTAB, REL_TEXT, REL_RODATA = 1, 2, 3, 4, 5, 6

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


def _elf(sections: list[tuple[str, int, int, int, bytes, int, int]], order: str = ">") -> bytes:
    names = b"\0" + b"".join(name.encode() + b"\0" for name, *_ in sections) + b".shstrtab\0"
    body = bytearray(ELF_HEADER_BYTES)
    headers, name_at = [bytes(SECTION_HEADER_BYTES)], 1
    for name, kind, flags, address, data, link, info in sections + [(".shstrtab", SHT_STRTAB, 0, 0, names, 0, 0)]:
        entry = SYMBOL_BYTES if kind == SHT_SYMTAB else (RELOCATION_BYTES if kind == SHT_REL else 0)
        headers.append(struct.pack(order + "10I", name_at, kind, flags, address, len(body), len(data), link, info,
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


def _candidate_obj(fn_name: str, code: list[int], rodata_words: list[int],
                   text_relocs: tuple[tuple[int, int], ...],
                   rodata_relocs: list[tuple[int, int]] = (),
                   data_name: str = "", order: str = ">") -> bytes:
    """Build a MIPS candidate object with `fn_name` in `.text` and its constant/table in `.rodata`."""
    text = _words(code, order)
    rodata = _words(rodata_words, order)
    symtab, strtab = _symbols([
        ("", 0, 0, STB_LOCAL, STT_SECTION, RODATA) if not data_name
        else (data_name, 0, len(rodata), STB_LOCAL, STT_OBJECT, RODATA),
        (fn_name, 0, len(text), STB_GLOBAL, STT_FUNC, TEXT),
    ], order)
    text_rel = [(at, rtype, 1) for at, rtype in text_relocs]
    data_rel = [(at, rtype, 2) for at, rtype in rodata_relocs]
    return _elf([
        (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0, text, 0, 0),
        (".rodata", SHT_PROGBITS, SHF_ALLOC, 0, rodata, 0, 0),
        (".symtab", SHT_SYMTAB, 0, 0, symtab, STRTAB, 2),
        (".strtab", SHT_STRTAB, 0, 0, strtab, 0, 0),
        (".rel.text", SHT_REL, 0, 0, _relocations(text_rel, order), SYMTAB, TEXT),
        (".rel.rodata", SHT_REL, 0, 0, _relocations(data_rel, order), SYMTAB, RODATA),
    ], order)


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
    rom[FN2_JTBL_ROM:FN2_JTBL_ROM + 16] = _words([FN2_VRAM + at for at in CASES])
    segs = [
        Segment("code_801377C0", OVL1_ROM, OVL1_END, OVL1_VRAM),
        Segment("code_8014E040", OVL2_ROM, OVL2_END, OVL2_VRAM),
    ]
    return rom, segs


def _judge_core(rom: bytes, segs: list[Segment], fn_row: dict, target: match.RomTarget, obj: bytes):
    net = object.__new__(Core)
    net._roms = {1: (bytes(rom), segs)}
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


def test_overlay_bin_tail_float_constant_is_verified():
    """A `.rodata` float constant in `code_801377C0`'s `bin` tail matches when equal and fails when different."""
    rom, segs = _repro_rom()
    relocs = ((FLOAT_HI_AT, match.R_MIPS_HI16), (FLOAT_LO_AT, match.R_MIPS_LO16))
    target = _patched_target(FN1_NAME, FN1_VRAM, FLOAT_CODE, FN1_FLOAT_VRAM, relocs, annotated=False)
    rom[FN1_ROM:FN1_ROM + len(target.code)] = target.code
    fn_row = {"name": FN1_NAME, "vram": FN1_VRAM, "size": len(target.code), "rom_offset": FN1_ROM}

    good_obj = _candidate_obj(FN1_NAME, FLOAT_CODE, [FLOAT_1_5], relocs)
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, good_obj)
    assert exact, problems

    bad_obj = _candidate_obj(FN1_NAME, FLOAT_CODE, [FLOAT_2_5], relocs)
    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, bad_obj)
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


@pytest.mark.parametrize("overlapping_count", [1, 2])
def test_own_overlay_bin_tail_wins_over_overlapping_unrelated_overlays(overlapping_count):
    """When one or more unrelated overlays cover the same VRAM as `fn`'s `.rodata` tail, `fn`'s own overlay tail
    wins instead of comparing against the foreign overlay's bytes or failing with overlay ambiguity."""
    rom, segs = _repro_rom()
    other_vram = 0x8014A000
    other_size = 0x4000
    for idx in range(overlapping_count):
        other_rom = len(rom)
        rom.extend(struct.pack(">I", 0x3C0FE700 + idx) * (other_size // 4))  # distinct foreign code
        segs.append(Segment(f"code_other_{idx}", other_rom, other_rom + other_size, other_vram))

    relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    target = _patched_target(FN1_NAME, FN1_VRAM, SWITCH_CODE, FN1_JTBL_VRAM, relocs, annotated=False)
    rom[FN1_ROM:FN1_ROM + len(target.code)] = target.code
    fn_row = {"name": FN1_NAME, "vram": FN1_VRAM, "size": len(target.code), "rom_offset": FN1_ROM}
    good_obj = _candidate_obj(FN1_NAME, SWITCH_CODE, list(CASES), relocs,
                              [(at, match.R_MIPS_32) for at in ENTRIES])

    _, exact, problems = _judge_core(bytes(rom), segs, fn_row, target, good_obj)
    assert exact, problems

    # Meanwhile, a caller inside one of the overlapping overlays still reads its own overlay's bytes.
    net = object.__new__(Core)
    net._roms = {1: (bytes(rom), segs)}
    other_fn = {"name": "other_fn", "vram": other_vram, "size": 4, "rom_offset": ROM_SIZE}
    assert net.reader({"id": 1}, other_fn)(FN1_JTBL_VRAM, 4) == struct.pack(">I", 0x3C0FE700)


def test_tail_reader_respects_boundaries_and_never_crosses_segments_or_eof():
    """Tail mapping stops strictly at the next mapped segment in ROM and at EOF, never reads before `seg.vram`,
    and never falls back into another unrelated segment's unmapped `bin` gap."""
    rom, segs = _repro_rom()
    # Sentinel bytes right at the start of code_8014E040 and right before code_801377C0
    rom[OVL1_ROM - 4:OVL1_ROM] = b"PRE!"
    rom[OVL2_ROM - 4:OVL2_ROM] = b"TAIL"
    rom[OVL2_ROM:OVL2_ROM + 4] = b"NEXT"
    rom[ROM_SIZE - 4:ROM_SIZE] = b"END!"

    net = object.__new__(Core)
    net._roms = {1: (bytes(rom), segs)}
    fn1 = {"name": FN1_NAME, "vram": FN1_VRAM, "size": 0x40, "rom_offset": FN1_ROM}
    fn2 = {"name": FN2_NAME, "vram": FN2_VRAM, "size": 0x40, "rom_offset": FN2_ROM}
    read1 = net.reader({"id": 1}, fn1)
    read2 = net.reader({"id": 1}, fn2)

    # Last 4 bytes of ovl1's bin gap are readable; crossing into ovl2's ROM start is refused.
    ovl1_tail_vram_end = OVL1_VRAM + (OVL2_ROM - OVL1_ROM)
    assert read1(ovl1_tail_vram_end - 4, 4) == b"TAIL"
    assert read1(ovl1_tail_vram_end - 2, 4) is None  # straddles into code_8014E040
    assert read1(ovl1_tail_vram_end, 4) is None      # starts at code_8014E040's ROM offset
    assert read1(OVL1_VRAM - 4, 4) is None           # before code_801377C0's start

    # Last 4 bytes of ovl2's bin gap before EOF are readable; crossing EOF is refused.
    ovl2_eof_vram = OVL2_VRAM + (ROM_SIZE - OVL2_ROM)
    assert read2(ovl2_eof_vram - 4, 4) == b"END!"
    assert read2(ovl2_eof_vram - 2, 4) is None
    assert read2(ovl2_eof_vram, 4) is None
    assert read2(OVL2_VRAM - 4, 4) is None

    # fn2 (in code_8014E040) must NOT read code_801377C0's unmapped bin tail (FN1_JTBL_VRAM < OVL2_VRAM).
    assert read2(FN1_JTBL_VRAM, 16) is None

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
    net = object.__new__(Core)
    net._roms = {1: (rom, segs)}
    fn = {"name": "f", "vram": 0x1000, "size": 4, "rom_offset": 0}
    assert net.reader({"id": 1}, fn)(0x1008, 4) is None


def test_existing_rom_project_with_splat_yaml_maps_overlay_tails_and_protects_main_bss(tmp_path):
    """End-to-end on a real `RomNetwork` project directory (no reimport required):
    - `code_801377C0` and `code_8014E040` read their `{type: bin}` tails via `reader` and `read_data`;
    - `main`, which declares `bss_size` and `{type: bss}`, does NOT extend into its following `{type: bin}`
      asset blob, so an initialized static for a `.bss` address is still skipped cleanly."""
    proj_dir = tmp_path / "overlay-game"
    proj_dir.mkdir()
    rom, ovl_segs = _repro_rom()
    main_rom, main_end, main_vram = 0x1000, 0x2000, 0x80000400
    main_bss_vram = main_vram + (main_end - main_rom)  # 0x80001400
    # Non-zero asset bytes immediately after `main` at ROM 0x2000..0xBF500
    rom[main_end:main_end + 0x100] = b"\xDE\xAD\xBE\xEF" * 0x40

    relocs = ((HI16_AT, match.R_MIPS_HI16), (LO16_AT, match.R_MIPS_LO16))
    t1 = _patched_target(FN1_NAME, FN1_VRAM, SWITCH_CODE, FN1_JTBL_VRAM, relocs, annotated=False)
    t2 = _patched_target(FN2_NAME, FN2_VRAM, SWITCH_CODE, FN2_JTBL_VRAM, relocs, annotated=False)
    rom[FN1_ROM:FN1_ROM + len(t1.code)] = t1.code
    rom[FN2_ROM:FN2_ROM + len(t2.code)] = t2.code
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

    # `main` has declared .bss, so its reader does NOT read asset bytes past main.rom_end.
    main_fn = {"name": "main_fn", "vram": main_vram, "size": 0x10, "rom_offset": main_rom}
    assert net.reader(proj, main_fn)(main_bss_vram + 0x10, 4) is None
    bss_relocs = ((0x00, match.R_MIPS_HI16), (0x04, match.R_MIPS_LO16))
    bss_target = _patched_target("main_fn", main_vram, FLAT_LOAD_CODE, main_bss_vram + 0x10, bss_relocs)
    bss_obj = _candidate_obj("main_fn", FLAT_LOAD_CODE, [0], bss_relocs)
    res = match.link(bss_obj, "main_fn", bss_target, net.symbols(pid), net.reader(proj, main_fn))
    assert res.exact, res.problems

    # `read_data` inspects both overlays' `.rodata` tails while keeping `main`'s `.bss` as `.bss`.
    out1 = net.read_data("game", f"0x{FN1_JTBL_VRAM:08X}", 16)
    assert "tail of code_801377C0" in out1 and f"{FN1_VRAM + CASES[0]:08x}" in out1.replace(" ", "").lower()
    out2 = net.read_data("game", f"0x{FN2_JTBL_VRAM:08X}", 16)
    assert "tail of code_8014E040" in out2 and f"{FN2_VRAM + CASES[0]:08x}" in out2.replace(" ", "").lower()
    assert "bss" in net.read_data("game", "g_main_bss", 16)
    assert "not in a loaded part" in net.read_data("game", f"0x{main_bss_vram + 0x20:08X}", 16)


def test_splat_pad_and_standalone_bss_and_non_splat_gaps_are_not_mapped(tmp_path):
    """A `[end, 'pad']` gap (PS2/PSP flat image), a standalone `type: bss` segment, a `bin` segment at a different
    VRAM, and a non-splat ELF layout (PS3) must never be read as an overlay `.rodata` tail."""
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
    assert net.reader(proj, fn)(0x10F00, 4) is None  # inside ELF file gap [0x1000, 0x2000) -> unmapped
