"""Offline regression tests for ROM config caching, single-entry toolchain lookups,
and incremental per-function classes/structs recovery caching (with overlay safety,
complete layout invalidation, and stale write-back guards).
"""

from __future__ import annotations

import functools
import json
import struct
import threading
from types import SimpleNamespace

import decompnet.network as network
from decompnet import classes, consoles, kits, structs, toolchains
from decompnet.app.engine import RomNetwork
from decompnet.arch import mips_fields
from decompnet.consoles import Console
from decompnet.network import Network
from decompnet.rom import Picked, split
from tests.test_classes import (
    BASE_VT,
    BGET,
    DNEW,
)
from tests.test_classes import (
    DATA as CLASS_DATA,
)
from tests.test_classes import (
    FUNCTIONS as CLASS_FUNCTIONS,
)
from tests.test_structs import (
    A0,
    CALLER,
    JR_RA,
    LH,
    LO16,
    LUI,
    LW,
    LWC1,
    NOP,
    READ,
    V0,
)
from tests.test_structs import (
    FUNCTIONS as STRUCT_FUNCTIONS,
)
from tests.test_structs import (
    code as mips_code,
)
from tests.test_structs import (
    fields as struct_fields,
)
from tests.test_structs import (
    i as mips_i,
)
from tests.test_structs import (
    jal as mips_jal,
)

RF = functools.partial(mips_fields.read_facts, big_endian=False)
DATUM = lambda a: a


def _asm_text_for(name: str, vram: int, rom_offset: int, code_bytes: bytes, *, big_endian: bool = False) -> str:
    """Minimal stored spimdisasm-shaped assembly matching `code_bytes`, so split_function can cut it offline."""
    fmt = ">" if big_endian else "<"
    words = struct.unpack(f"{fmt}{len(code_bytes) // 4}I", code_bytes)
    lines = [f"glabel {name}"]
    for idx, word in enumerate(words):
        off = rom_offset + idx * 4
        addr = vram + idx * 4
        lines.append(f"/* {off:X} {addr:08X} {word:08X} */  nop")
    return "\n".join(lines) + "\n"


def _rom_net(tmp_path, funcs: list[tuple[str, int, int, bytes, list]], *,
             extra_symbols: list[tuple[str, int, int, str]] = (),
             rom_bytes: bytes | None = None,
             segments: list[dict] | None = None,
             big_endian: bool = False) -> tuple[RomNetwork, int, str]:
    """Create a real SQLite-backed RomNetwork project (PS2 little-endian MIPS by default) with no compiler needed."""
    root = tmp_path / "game"
    root.mkdir(parents=True, exist_ok=True)
    if rom_bytes is None:
        rom_bytes = b"\x00" * 0x40000
    (root / "game.elf").write_bytes(rom_bytes)
    if segments is None:
        segments = [{"name": "code", "rom_start": 0, "rom_end": len(rom_bytes), "vram": 0x100000}]
    cfg = {
        "kind": "rom",
        "platform": "ps2",
        "big_endian": big_endian,
        "gp": 0,
        "rom": {"file": "game.elf", "program": "game.elf", "sha1": "test-sha1"},
        "segments": segments,
        "compiler": {"toolchain": "ee-gcc-3.2", "flags": ["-O2"], "timeout": 20},
    }
    net = RomNetwork(tmp_path / "app.db", tmp_path)
    with net.store.tx() as db:
        pid = db.execute(
            "INSERT INTO projects(slug, name, root, arch, big_endian, config) VALUES(?, ?, ?, ?, ?, ?)",
            ("game", "Test Game", str(root), "mips", int(big_endian), json.dumps(cfg)),
        ).lastrowid
        db.execute(
            "INSERT INTO context_versions(project_id, version, header, created_at, unit) VALUES(?, 1, '', 0, '')",
            (pid,),
        )
        for name, vram, rom_offset, target, relocs in funcs:
            asm = _asm_text_for(name, vram, rom_offset, target, big_endian=big_endian)
            db.execute(
                "INSERT INTO functions(project_id, name, size, n_insns, target, relocs, asm, unit, vram, rom_offset, status) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, 'code', ?, ?, 'open')",
                (pid, name, len(target), len(target) // 4, target, json.dumps(relocs), asm, vram, rom_offset),
            )
            db.execute(
                "INSERT OR IGNORE INTO symbols(project_id, name, address, size, kind) VALUES(?, ?, ?, ?, 'func')",
                (pid, name, vram, len(target)),
            )
        for name, addr, size, kind in extra_symbols:
            db.execute(
                "INSERT OR REPLACE INTO symbols(project_id, name, address, size, kind) VALUES(?, ?, ?, ?, ?)",
                (pid, name, addr, size, kind),
            )
    return net, pid, "game"


# ---------------------------------------------------------------------------
# 1. Network.cfg() caching across _compile, _brief, and claim_row
# ---------------------------------------------------------------------------

def test_network_cfg_caches_by_text_reparses_on_change_and_is_inherited(monkeypatch):
    network._settings.clear()
    calls = 0
    real_loads = json.loads

    def counting_loads(text, *args, **kwargs):
        nonlocal calls
        calls += 1
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(network.json, "loads", counting_loads)
    assert RomNetwork.cfg is Network.cfg

    proj_a = {"config": '{"compiler": {"toolchain": "ee-gcc-3.2"}, "claim_order": "easiest"}'}
    first = Network.cfg(proj_a)
    second = Network.cfg(proj_a)
    assert first is second
    assert calls == 1

    # Different config text triggers a fresh parse and returns the updated settings.
    proj_b = {"config": '{"compiler": {"toolchain": "ee-gcc-3.2"}, "claim_order": "hardest"}'}
    third = Network.cfg(proj_b)
    assert third is not first and third["claim_order"] == "hardest"
    assert calls == 2

    # Eviction caps cached entries at SETTINGS_KEPT.
    for idx in range(network.SETTINGS_KEPT + 3):
        Network.cfg({"config": json.dumps({"version": idx})})
    assert len(network._settings) <= network.SETTINGS_KEPT


def test_network_hot_paths_reuse_cached_cfg_and_never_mutate_it(tmp_path, monkeypatch):
    network._settings.clear()
    net = Network(tmp_path / "app.db")
    cfg_dict = {
        "kind": "rom",
        "platform": "n64",
        "compiler": {"toolchain": "gcc-2.7.2-kmc", "flags": ["-O2"]},
        "compiler_ranges": [{"start": 0x80001000, "end": 0x80002000, "toolchain": "ido-7.1", "flags": ["-O2"]}],
        "claim_order": "easiest",
    }
    cfg_text = json.dumps(cfg_dict)
    with net.store.tx() as db:
        pid = db.execute(
            "INSERT INTO projects(slug, name, root, arch, big_endian, config) VALUES('p', 'P', ?, 'mips', 1, ?)",
            (str(tmp_path), cfg_text),
        ).lastrowid
        db.execute(
            "INSERT INTO context_versions(project_id, version, header, created_at, unit) VALUES(?, 1, '', 0, '')",
            (pid,),
        )
        db.execute(
            "INSERT INTO functions(project_id, name, size, n_insns, target, relocs, asm, unit, vram, status) "
            "VALUES(?, 'small_fn', 8, 2, ?, '[]', 'nop', '', ?, 'open')",
            (pid, b"\x00" * 8, 0x80001000),
        )
        db.execute(
            "INSERT INTO functions(project_id, name, size, n_insns, target, relocs, asm, unit, vram, status) "
            "VALUES(?, 'big_fn', 40, 10, ?, '[]', 'nop', '', ?, 'open')",
            (pid, b"\x00" * 40, 0x80003000),
        )
    token = net.register_agent("agent-1")
    agent = net.authenticate(token)
    proj = net._project("p")
    small_fn = net._function("small_fn", "p")

    # Warm the cache once, then count any further json.loads calls on config blobs.
    cached_cfg = Network.cfg(proj)
    config_parses = 0
    real_loads = json.loads

    def spy_loads(text, *args, **kwargs):
        nonlocal config_parses
        if isinstance(text, str) and '"compiler"' in text:
            config_parses += 1
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(network.json, "loads", spy_loads)
    seen_compile_cfgs = []
    monkeypatch.setattr(network, "compiler_config", lambda root, c: (seen_compile_cfgs.append(c), c)[1])
    monkeypatch.setattr(network, "compile_source", lambda config, header, source: SimpleNamespace(ok=True, obj=b"", log=""))

    # 1. _compile uses self.cfg(proj) and does not mutate the cached dict when applying compiler_ranges.
    net._compile(proj, "", "void small_fn(void) {}", small_fn)
    assert config_parses == 0
    assert seen_compile_cfgs[0]["compiler"]["toolchain"] == "ido-7.1"
    assert cached_cfg["compiler"]["toolchain"] == "gcc-2.7.2-kmc"

    # 2. claim_row uses self.cfg(proj) and honors claim_order="easiest" (claims small_fn first).
    claimed = net.claim_row(agent, "p")
    assert claimed is not None and claimed["name"] == "small_fn"
    assert config_parses == 0

    # 3. _brief uses self.cfg(proj) without re-parsing config.
    brief = net._brief(small_fn, agent, header="VIEW")
    assert "small_fn" in brief and "ido-7.1" in brief
    assert config_parses == 0

    # 4. Updating config text in DB reparses once and takes effect immediately in claim_row.
    net.release(agent, "small_fn", "done", "p")
    updated = {**cfg_dict, "claim_order": "hardest"}
    with net.store.tx() as db:
        db.execute("UPDATE projects SET config=? WHERE id=?", (json.dumps(updated), pid))
    token2 = net.register_agent("agent-2")
    agent2 = net.authenticate(token2)
    claimed2 = net.claim_row(agent2, "p")
    assert claimed2 is not None and claimed2["name"] == "big_fn"
    assert config_parses == 1
    # A subsequent read of the same updated config text hits cache again.
    net._brief(claimed2, agent2, header="VIEW")
    assert config_parses == 1


# ---------------------------------------------------------------------------
# 2. Single-entry toolchain lookups (no full toolchains.registry() rebuilds)
# ---------------------------------------------------------------------------

def test_builds_cplusplus_uses_single_entry_without_rebuilding_registry(tmp_path, monkeypatch):
    assert toolchains.registry is toolchains._REGISTRY
    net = RomNetwork(tmp_path / "app.db", tmp_path)
    created = []
    real_cls = toolchains.Toolchain

    def spy_cls(*args, **kwargs):
        created.append(kwargs.get("id") or (args[0] if args else None))
        return real_cls(*args, **kwargs)

    monkeypatch.setattr(toolchains, "Toolchain", spy_cls)

    def proj_for(tid: str) -> dict:
        return {"config": json.dumps({"kind": "rom", "compiler": {"toolchain": tid, "flags": []}})}

    assert net._builds_cplusplus(proj_for("ee-gcc-3.2"), 0x100000) is True
    assert created == ["ee-gcc-3.2"]  # one Toolchain built, not all 66+ from registry()

    created.clear()
    assert net._builds_cplusplus(proj_for("gcc-2.7.2-kmc"), 0x100000) is False
    assert created == ["gcc-2.7.2-kmc"]

    # Unknown toolchain falls back to kits.own_compiler, never rebuilding the full 66+ entry registry.
    full_reg_size = len(toolchains._registry_data())
    created.clear()
    assert net._builds_cplusplus(proj_for("not-a-real-compiler"), 0x100000) is False
    assert set(created) <= {k.id for k in kits.KITS} and len(set(created)) < full_reg_size

    created.clear()
    monkeypatch.setattr(kits, "own_compiler", lambda tid: None)
    assert net._builds_cplusplus(proj_for("not-a-real-compiler"), 0x100000) is False
    assert created == []

    # User's own compiler falls back to its `like` pack without rebuilding the full registry.
    created.clear()
    monkeypatch.setattr(kits, "own_compiler", lambda tid: SimpleNamespace(like="ee-gcc-3.2") if tid == "own-ee" else None)
    assert net._builds_cplusplus(proj_for("own-ee"), 0x100000) is True
    assert created == ["ee-gcc-3.2"]

    # Monkeypatched toolchains.registry() is still honored through _entry().
    fake_tc = real_cls(id="custom-cpp", name="Custom", license="MIT", source="test", cplusplus=True)
    monkeypatch.setattr(toolchains, "registry", lambda: {"custom-cpp": fake_tc})
    assert net._builds_cplusplus(proj_for("custom-cpp"), 0x100000) is True


def test_installable_compilers_uses_single_entry_without_rebuilding_registry(monkeypatch):
    assert toolchains.registry is toolchains._REGISTRY
    full_reg = toolchains.registry()
    created = []
    real_cls = toolchains.Toolchain

    def spy_cls(*args, **kwargs):
        created.append(kwargs.get("id") or (args[0] if args else None))
        return real_cls(*args, **kwargs)

    monkeypatch.setattr(toolchains, "Toolchain", spy_cls)

    # PROJECT console compilers live in packs, not individual registry entries: 0 Toolchain builds.
    gc = consoles.get("gc")
    assert gc.installable_compilers() == []
    assert created == []

    # ROM console only instantiates its own compilers (plus its kit check), never the full 66+ entry registry.
    n64 = consoles.get("n64")
    expected = [c.id for c in n64.compilers if c.id in full_reg and full_reg[c.id].supported]
    created.clear()
    assert n64.installable_compilers() == expected
    allowed = {c.id for c in n64.fixed_compilers} | set(n64.kits)
    assert set(created) <= allowed and len(set(created)) < len(full_reg)

    # Monkeypatched toolchains.registry() continues to work.
    fake_tc = real_cls(id=n64.compilers[0].id, name="Fake", license="MIT", source="test",
                       parts=[{"url": "https://example/x.tar.gz"}])
    monkeypatch.setattr(toolchains, "registry", lambda: {fake_tc.id: fake_tc})
    assert n64.installable_compilers() == [fake_tc.id]


# ---------------------------------------------------------------------------
# 3. structs.extract + structs.recover_from split & incremental correctness
# ---------------------------------------------------------------------------

def test_structs_extract_and_recover_from_equal_full_recover():
    read_addr = STRUCT_FUNCTIONS[0][0]
    caller_addr, caller_code, caller_relocs = STRUCT_FUNCTIONS[1]
    caller_arg0 = (structs.ARGUMENT, caller_addr, 0)

    facts = structs.extract(STRUCT_FUNCTIONS, RF, DATUM)
    assert set(facts) == {f[0] for f in STRUCT_FUNCTIONS}
    assert struct_fields(structs.recover_from(facts), caller_arg0) == struct_fields(
        structs.recover(STRUCT_FUNCTIONS, RF, DATUM), caller_arg0
    )

    partial = structs.extract(STRUCT_FUNCTIONS, RF, DATUM, only={read_addr})
    assert set(partial) == {read_addr} and partial[read_addr] == facts[read_addr]

    # Split caller at a 16-byte boundary: unchanged READ keeps identical Facts, and incremental merge == full rebuild.
    head = (caller_addr, caller_code[:16], [r for r in caller_relocs if r[0] < 16])
    tail = (caller_addr + 16, caller_code[16:], [[r[0] - 16, r[1], r[2]] for r in caller_relocs if r[0] >= 16])
    new_corpus = [STRUCT_FUNCTIONS[0], head, tail]
    fresh = structs.extract(new_corpus, RF, DATUM, only={caller_addr, caller_addr + 16})
    merged = {addr: (fresh[addr] if addr in fresh else facts[addr]) for addr, _, _ in new_corpus}
    assert merged == structs.extract(new_corpus, RF, DATUM)
    assert struct_fields(structs.recover_from(merged), caller_arg0) == struct_fields(
        structs.recover(new_corpus, RF, DATUM), caller_arg0
    )


def test_structs_recover_from_is_independent_of_dict_order():
    """#493 review: recover_from() must always unify callers in ascending address order, matching recover()
    even when its input dict was inserted out of address order."""
    tail_addr, other_addr, callee_addr = 0x100008, 0x100100, 0x100300
    tail_code = mips_code(mips_i(LW, A0, V0, 0), mips_jal(callee_addr), NOP, JR_RA, NOP)
    other_code = mips_code(mips_i(LH, A0, V0, 0), mips_jal(callee_addr), NOP, JR_RA, NOP)
    callee_code = mips_code(mips_i(LW, A0, V0, 4), JR_RA, NOP)
    raw = [
        (other_addr, other_code, []),
        (callee_addr, callee_code, []),
        (tail_addr, tail_code, []),
    ]
    full = structs.recover(raw, RF, DATUM)
    extracted = structs.extract(raw, RF, DATUM)
    unsorted_facts = {
        other_addr: extracted[other_addr],
        callee_addr: extracted[callee_addr],
        tail_addr: extracted[tail_addr],
    }
    recovered = structs.recover_from(unsorted_facts)
    for addr, want in (
        (tail_addr, {0: ("s32", 1), 4: ("s32", 1)}),
        (other_addr, {0: ("s16", 1)}),
        (callee_addr, {0: ("s32", 1), 4: ("s32", 1)}),
    ):
        key = (structs.ARGUMENT, addr, 0)
        assert struct_fields(full, key) == want
        assert struct_fields(recovered, key) == want


def test_structs_extract_data_start_handles_overlapping_overlays():
    """When two overlays share a start address with different sizes, an address inside the longer overlay is code
    regardless of input ordering."""
    seen_data_start = []

    def probe(addr, code, relocs, *, datum):
        seen_data_start.append((addr, datum(0x100020)))
        return structs.Facts()

    # Longer overlay [0x100000, 0x100040) before shorter overlay [0x100000, 0x100010).
    mapping = {
        (0x100000, 0x1000): (0x100000, b"\x00" * 0x40, []),
        (0x100000, 0x2000): (0x100000, b"\x00" * 0x10, []),
    }
    structs.extract(mapping, probe, lambda a: a)
    assert seen_data_start == [(0x100000, None), (0x100000, None)]


# ---------------------------------------------------------------------------
# 4. Incremental classes() & structs() on RomNetwork across cut & insert
# ---------------------------------------------------------------------------

def test_incremental_classes_and_structs_across_cut_reuse_unchanged_and_match_full(tmp_path, monkeypatch):
    # Build a ROM containing the vtable data for CLASS_FUNCTIONS and functions combining class + struct patterns.
    vtable_blob = CLASS_DATA[BASE_VT]
    rom = bytearray(0x210000)
    rom[BASE_VT - 0x100000:BASE_VT - 0x100000 + len(vtable_blob)] = vtable_blob

    # Add a splittable 32-byte function at 0x100500 (reads arg0+4, then arg0+8).
    split_addr = 0x100500
    split_code = mips_code(
        mips_i(LW, A0, V0, 4), NOP, JR_RA, NOP,
        mips_i(LH, A0, V0, 8), NOP, JR_RA, NOP,
    )
    funcs = [
        (f"func_{addr:08X}", addr, addr - 0x100000, code_bytes, relocs)
        for addr, code_bytes, relocs in CLASS_FUNCTIONS
    ] + [
        ("func_00100500", split_addr, split_addr - 0x100000, split_code, []),
    ]
    net, pid, slug = _rom_net(tmp_path, funcs, rom_bytes=bytes(rom))
    proj = net.project_row(slug)

    scanned = []
    real_scan = classes.scan
    monkeypatch.setattr(classes, "scan", lambda c, r, be: (scanned.append(len(c)), real_scan(c, r, be))[1])

    extracted = []
    real_read_facts = mips_fields.read_facts

    def spy_read_facts(addr, code_bytes, relocs, **kwargs):
        extracted.append(addr)
        return real_read_facts(addr, code_bytes, relocs, **kwargs)

    monkeypatch.setattr("decompnet.arch.get", lambda name: SimpleNamespace(
        features=frozenset({"classes", "structs", "boundaries"}),
        field_accesses=spy_read_facts,
        is_padding=lambda code, be: False,
        ends_in_delay_branch=lambda code, be: False,
    ))

    cls_before = net.classes(proj)
    st_before = net.structs(proj)
    assert cls_before is not None and st_before is not None
    assert len(scanned) == len(funcs)
    assert len(extracted) == len(funcs)

    # Cut func_00100500 in half at 0x100510: unchanged functions must NOT be re-scanned or re-extracted.
    scanned.clear()
    extracted.clear()
    fn = net._function("func_00100500", slug)
    gen_before = net._layout_gen.get(pid, 0)
    net._cut(proj, fn, split_addr + 16, "func_00100510", net.symbols(pid), None, "split", "cut")
    assert pid not in net._xrefs
    assert net._layout_gen[pid] == gen_before + 1
    assert pid in net._scan_cache and pid in net._facts_cache

    cls_after = net.classes(proj)
    st_after = net.structs(proj)
    assert len(scanned) == 2  # only shrunk head + new tail
    assert set(extracted) == {split_addr, split_addr + 16}

    # Verify incremental outputs match full from-scratch recovery identically.
    rows = net.store.all("SELECT vram, target, relocs FROM functions WHERE project_id=? ORDER BY vram, id", pid)
    raw = [(r["vram"], r["target"], json.loads(r["relocs"])) for r in rows]
    full_cls = classes.recover(raw, net.reader(proj), False)
    assert set(cls_after.by_vtable) == set(full_cls.by_vtable)
    for vt in full_cls.by_vtable:
        assert cls_after.by_vtable[vt].slots == full_cls.by_vtable[vt].slots
        assert cls_after.by_vtable[vt].ctors == full_cls.by_vtable[vt].ctors
        assert cls_after.by_vtable[vt].parent == full_cls.by_vtable[vt].parent
        assert {o: f.ctype() for o, f in cls_after.by_vtable[vt].fields.items()} == {
            o: f.ctype() for o, f in full_cls.by_vtable[vt].fields.items()
        }

    syms = net.symbols(pid)
    full_st = structs.recover(raw, RF, lambda a: a - syms.name_at(a)[1])
    for addr in (split_addr, split_addr + 16, BGET, DNEW):
        key = (structs.ARGUMENT, addr, 0)
        assert (st_after.type_of(key) is None) == (full_st.type_of(key) is None)
        if full_st.type_of(key) is not None:
            assert struct_fields(st_after, key) == struct_fields(full_st, key)


def test_split_preserves_address_order_for_conflicting_callers(tmp_path, monkeypatch):
    """#493 review: a split's tail gets the newest DB row id, but _corpus/_facts/recover_from must still
    process functions in ascending address order so conflicting callers unify identically to full recover()."""
    head_addr, tail_addr, other_addr, callee_addr = 0x100000, 0x100008, 0x100100, 0x100300
    # func_00100000 will be split at 0x100008: head is jr ra; nop, tail reads arg0+0 as s32 and calls 0x100300.
    combined_code = mips_code(
        JR_RA, NOP,
        mips_i(LW, A0, V0, 0), mips_jal(callee_addr), NOP, JR_RA, NOP,
    )
    # func_00100100 reads arg0+0 as s16 and calls 0x100300.
    other_code = mips_code(mips_i(LH, A0, V0, 0), mips_jal(callee_addr), NOP, JR_RA, NOP)
    # func_00100300 reads arg0+4 as s32.
    callee_code = mips_code(mips_i(LW, A0, V0, 4), JR_RA, NOP)

    funcs = [
        ("func_00100000", head_addr, 0, combined_code, []),
        ("func_00100100", other_addr, 0x100, other_code, []),
        ("func_00100300", callee_addr, 0x300, callee_code, []),
    ]
    net, pid, slug = _rom_net(tmp_path, funcs)
    proj = net.project_row(slug)

    extracted = []
    real_read_facts = mips_fields.read_facts

    def spy_read_facts(addr, code_bytes, relocs, **kwargs):
        extracted.append(addr)
        return real_read_facts(addr, code_bytes, relocs, **kwargs)

    monkeypatch.setattr("decompnet.arch.get", lambda name: SimpleNamespace(
        features=frozenset({"classes", "structs", "boundaries"}),
        field_accesses=spy_read_facts,
        is_padding=lambda code, be: False,
        ends_in_delay_branch=lambda code, be: False,
    ))

    # Warm caches before the split so func_00100100 and func_00100300 are cached.
    assert net.structs(proj) is not None
    assert set(extracted) == {head_addr, other_addr, callee_addr}

    # Split func_00100000 at 0x100008: tail gets the newest row id (> func_00100100 and func_00100300).
    extracted.clear()
    net._cut(proj, net._function("func_00100000", slug), tail_addr, "func_00100008",
             net.symbols(pid), None, "split", "split conflicting caller")
    tail_row = net._function("func_00100008", slug)
    other_row = net._function("func_00100100", slug)
    callee_row = net._function("func_00100300", slug)
    assert tail_row["id"] > callee_row["id"] > other_row["id"]

    # _corpus must order by (vram, id), placing tail 0x100008 before 0x100100 and 0x100300.
    assert [vram for _, vram, _, _, _ in net._corpus(pid)] == [head_addr, tail_addr, other_addr, callee_addr]

    # Incremental structs() only re-extracts the split head and tail, yet matches address-sorted full recover().
    st_after = net.structs(proj)
    assert set(extracted) == {head_addr, tail_addr}

    rows = net.store.all("SELECT vram, target, relocs FROM functions WHERE project_id=? ORDER BY id", pid)
    raw = [(r["vram"], r["target"], json.loads(r["relocs"])) for r in rows]
    syms = net.symbols(pid)
    full_st = structs.recover(raw, RF, lambda a: a - syms.name_at(a)[1])

    want = {
        tail_addr: {0: ("s32", 1), 4: ("s32", 1)},
        other_addr: {0: ("s16", 1)},
        callee_addr: {0: ("s32", 1), 4: ("s32", 1)},
    }
    for addr, expected in want.items():
        key = (structs.ARGUMENT, addr, 0)
        assert struct_fields(full_st, key) == expected
        assert struct_fields(st_after, key) == expected

    # Restarting (cold RomNetwork reading the same SQLite DB) produces the exact same layouts.
    cold = RomNetwork(tmp_path / "app.db", tmp_path)
    st_cold = cold.structs(cold.project_row(slug))
    for addr, expected in want.items():
        assert struct_fields(st_cold, (structs.ARGUMENT, addr, 0)) == expected


def test_insert_function_reuses_scans_and_invalidates_facts(tmp_path, monkeypatch):
    funcs = [
        ("func_00100000", READ, 0, STRUCT_FUNCTIONS[0][1], STRUCT_FUNCTIONS[0][2]),
        ("func_00100100", CALLER, 0x100, STRUCT_FUNCTIONS[1][1], STRUCT_FUNCTIONS[1][2]),
    ]
    net, pid, slug = _rom_net(tmp_path, funcs)
    proj = net.project_row(slug)

    scanned = []
    real_scan = classes.scan
    monkeypatch.setattr(classes, "scan", lambda c, r, be: (scanned.append(c), real_scan(c, r, be))[1])

    assert net.classes(proj) is not None
    assert net.structs(proj) is not None
    assert len(scanned) == 2
    assert pid in net._scan_cache and pid in net._facts_cache
    gen_before = net._layout_gen.get(pid, 0)

    # Insert a new function over previously non-code bytes (covers _add_function and rooms._add_saved).
    new_addr = 0x100200
    new_code = mips_code(mips_i(LW, A0, V0, 0x20), JR_RA, NOP)
    new_lines = [
        split.AsmLine(0x200 + 4 * idx, new_addr + 4 * idx, word, "nop", "")
        for idx, word in enumerate(struct.unpack("<3I", new_code))
    ]
    new_fn = split.RomFunction("func_00100200", new_addr, len(new_code), "code", new_lines, tmp_path / "new.s")
    new_fn.rom = 0x200

    scanned.clear()
    net._insert_function(proj, "code", new_fn, "func_00100200", net.symbols(pid))
    assert pid not in net._facts_cache
    assert pid not in net._xrefs
    assert net._layout_gen[pid] == gen_before + 1
    assert pid in net._scan_cache  # unchanged functions' scans survive

    # Next classes() scans ONLY the new function; structs() rebuilds cleanly and matches full recover.
    assert net.classes(proj) is not None
    assert len(scanned) == 1
    st = net.structs(proj)
    assert st is not None
    assert struct_fields(st, (structs.ARGUMENT, new_addr, 0)) == {0x20: ("s32", 1)}


# ---------------------------------------------------------------------------
# 5. Complete invalidation across rename, remote layout, extend, reimport, remove
# ---------------------------------------------------------------------------

def test_rename_symbols_keeps_caches_unless_data_boundary_moves(tmp_path, monkeypatch):
    """#493 review: renaming a function, an existing data symbol, or an uncovered automatic data address moves no
    name_at() boundary and must keep xrefs, classes, structs and _facts_cache warm (zero rebuilds). Naming a new
    symbol inside an existing data span (or changing an existing symbol's size) invalidates structs + _facts_cache
    and recomputes accurately while keeping xrefs, classes and _scan_cache intact."""
    data_addr = 0x110000
    inner_addr = 0x110004
    uncovered_addr = 0x120000
    reader_code = mips_code(
        mips_i(LUI, 0, V0, 0x11), mips_i(LW, V0, V0, 4),
        mips_i(LUI, 0, V0, 0x12), mips_i(LH, V0, V0, 0),
        JR_RA, NOP,
    )
    reader_relocs = [[4, LO16, inner_addr], [12, LO16, uncovered_addr]]
    funcs = [
        ("func_00100000", READ, 0, reader_code, reader_relocs),
        ("func_00100100", CALLER, 0x100, STRUCT_FUNCTIONS[1][1], STRUCT_FUNCTIONS[1][2]),
    ]
    net, pid, slug = _rom_net(tmp_path, funcs, extra_symbols=[("D_00110000", data_addr, 16, "data")])
    proj = net.project_row(slug)
    agent, _ = net.local_agent("renamer")

    scanned = []
    real_scan = classes.scan
    monkeypatch.setattr(classes, "scan", lambda c, r, be: (scanned.append(c), real_scan(c, r, be))[1])

    from_scans_calls = 0
    real_from_scans = classes.from_scans

    def spy_from_scans(*args, **kwargs):
        nonlocal from_scans_calls
        from_scans_calls += 1
        return real_from_scans(*args, **kwargs)

    monkeypatch.setattr(classes, "from_scans", spy_from_scans)

    extracted = []
    real_read_facts = mips_fields.read_facts

    def spy_read_facts(addr, code_bytes, relocs, **kwargs):
        extracted.append(addr)
        return real_read_facts(addr, code_bytes, relocs, **kwargs)

    monkeypatch.setattr("decompnet.arch.get", lambda name: SimpleNamespace(
        features=frozenset({"classes", "structs", "boundaries"}),
        field_accesses=spy_read_facts,
    ))

    recover_from_calls = 0
    real_recover_from = structs.recover_from

    def spy_recover_from(*args, **kwargs):
        nonlocal recover_from_calls
        recover_from_calls += 1
        return real_recover_from(*args, **kwargs)

    monkeypatch.setattr(structs, "recover_from", spy_recover_from)

    # Warm xrefs, classes and structs once.
    xrefs_0 = net.xrefs(proj)
    cls_0 = net.classes(proj)
    st_0 = net.structs(proj)
    facts_0 = net._facts_cache[pid]
    scans_0 = net._scan_cache[pid]
    gen_0 = net._layout_gen.get(pid, 0)
    assert len(scanned) == 2 and from_scans_calls == 1
    assert len(extracted) == 2 and recover_from_calls == 1
    assert struct_fields(st_0, (structs.GLOBAL, data_addr)) == {4: ("s32", 1)}
    assert struct_fields(st_0, (structs.GLOBAL, uncovered_addr)) == {0: ("s16", 1)}
    assert st_0.type_of((structs.GLOBAL, inner_addr)) is None

    # 1. Renaming a function, an existing data symbol, and an uncovered auto data symbol (size 0):
    #    NONE of these move a name_at() boundary, so every recovery cache stays hot with zero rebuilds.
    scanned.clear()
    extracted.clear()
    from_scans_calls = recover_from_calls = 0
    for old, new in (
        ("func_00100000", "read_globals"),
        ("D_00110000", "g_entity"),
        ("D_00120000", "g_flag"),
    ):
        res = net.rename_symbols(agent, slug, [(old, new)])
        assert res.startswith("✅"), res
        assert net._xrefs[pid] is xrefs_0
        assert net.xrefs(proj) is xrefs_0
        assert net.classes(proj) is cls_0
        assert net.structs(proj) is st_0
        assert net._facts_cache[pid] is facts_0
        assert net._scan_cache[pid] is scans_0
        assert net._layout_gen.get(pid, 0) == gen_0

    assert scanned == [] and from_scans_calls == 0
    assert extracted == [] and recover_from_calls == 0
    # Symbol lookup and guess_struct immediately reflect the new names without rebuilding structs.
    assert net.symbols(pid).label(data_addr) == "g_entity"
    assert net.symbols(pid).label(uncovered_addr) == "g_flag"
    assert "g_entity" in net.guess_struct(slug, "read_globals", "g_entity")
    assert "g_flag" in net.guess_struct(slug, "read_globals", "g_flag")
    assert extracted == [] and recover_from_calls == 0

    # 2. Naming an automatic symbol INSIDE g_entity (0x110004 inside 0x110000..0x110010) DOES move a boundary:
    #    drops structs and _facts_cache and bumps _layout_gen, while keeping xrefs, classes and _scan_cache warm.
    res = net.rename_symbols(agent, slug, [("D_00110004", "g_inner")])
    assert res.startswith("✅"), res
    assert net._xrefs[pid] is xrefs_0
    assert "structs" not in xrefs_0
    assert xrefs_0["classes"] is cls_0
    assert pid not in net._facts_cache
    assert net._scan_cache[pid] is scans_0
    assert net._layout_gen[pid] == gen_0 + 1

    # classes() stays warm (0 scans, 0 from_scans); structs() rebuilds accurately around the new boundary.
    assert net.classes(proj) is cls_0
    assert scanned == [] and from_scans_calls == 0
    st_split = net.structs(proj)
    assert st_split is not st_0
    assert len(extracted) == 2 and recover_from_calls == 1
    assert struct_fields(st_split, (structs.GLOBAL, inner_addr)) == {0: ("s32", 1)}
    assert st_split.type_of((structs.GLOBAL, data_addr)) is None
    assert struct_fields(st_split, (structs.GLOBAL, uncovered_addr)) == {0: ("s16", 1)}

    # 3. Renaming the now-existing g_inner symbol again moves NO boundary: zero rebuilds.
    facts_split = net._facts_cache[pid]
    gen_split = net._layout_gen[pid]
    extracted.clear()
    recover_from_calls = 0
    res = net.rename_symbols(agent, slug, [("g_inner", "g_inner_hp")])
    assert res.startswith("✅"), res
    assert net.structs(proj) is st_split
    assert net._facts_cache[pid] is facts_split
    assert net._layout_gen[pid] == gen_split
    assert extracted == [] and recover_from_calls == 0

    # 4. Edge case: renaming via an alternate auto prefix (data_00110000) over a sized D_00110000 symbol
    #    replaces size=16 with size=0; prev.size != s.size must still invalidate and recompute accurately.
    other_net, other_pid, other_slug = _rom_net(
        tmp_path / "alt",
        [("func_00100000", READ, 0, reader_code, reader_relocs)],
        extra_symbols=[("D_00110000", data_addr, 16, "data")],
    )
    other_proj = other_net.project_row(other_slug)
    other_agent, _ = other_net.local_agent("renamer2")
    st_before = other_net.structs(other_proj)
    assert struct_fields(st_before, (structs.GLOBAL, data_addr)) == {4: ("s32", 1)}
    gen_before = other_net._layout_gen.get(other_pid, 0)
    res = other_net.rename_symbols(other_agent, other_slug, [("data_00110000", "g_shrunk")])
    assert res.startswith("✅"), res
    assert other_pid not in other_net._facts_cache
    assert other_net._layout_gen[other_pid] == gen_before + 1
    st_shrunk = other_net.structs(other_proj)
    assert struct_fields(st_shrunk, (structs.GLOBAL, inner_addr)) == {0: ("s32", 1)}
    assert st_shrunk.type_of((structs.GLOBAL, data_addr)) is None


def test_rejected_rename_never_exposes_trial_symbols_or_poisons_facts_cache(tmp_path, monkeypatch):
    """#493 review: a rejected rename must never leak its trial symbol table through symbols() or leave
    trial-boundary facts in _facts_cache across later splits, while regression_test's own judge calls still
    receive the trial table."""
    data_addr = 0x110000
    inner_addr = 0x110004
    reader_code = mips_code(mips_i(LUI, 0, V0, 0x11), mips_i(LW, V0, V0, 4), JR_RA, NOP)
    reader_relocs = [[4, LO16, inner_addr]]
    matched_code = mips_code(JR_RA, NOP)
    split_addr = 0x100500
    split_code = mips_code(
        mips_i(LW, A0, V0, 4), NOP, JR_RA, NOP,
        mips_i(LH, A0, V0, 8), NOP, JR_RA, NOP,
        mips_i(LW, A0, V0, 12), NOP, JR_RA, NOP,
    )
    funcs = [
        ("func_00100000", 0x100000, 0, reader_code, reader_relocs),
        ("matched_fn", 0x100200, 0x200, matched_code, []),
        ("func_00100500", split_addr, 0x500, split_code, []),
    ]
    net, pid, slug = _rom_net(tmp_path, funcs, extra_symbols=[("D_00110000", data_addr, 16, "data")])
    with net.store.tx() as db:
        db.execute(
            "UPDATE functions SET status='matched', matched_source='int matched_fn(void) { return 0; }' "
            "WHERE project_id=? AND name='matched_fn'",
            (pid,),
        )
    proj = net.project_row(slug)
    agent, _ = net.local_agent("renamer")

    # Baseline: 0x110004 is offset +4 of D_00110000.
    baseline = net.structs(proj)
    assert struct_fields(baseline, (structs.GLOBAL, data_addr)) == {4: ("s32", 1)}
    assert baseline.type_of((structs.GLOBAL, inner_addr)) is None

    # 1. Concurrent thread calls structs() while a rename is running regression_test and then rejected.
    net._invalidate_facts(pid)
    in_regression = threading.Event()
    allow_finish = threading.Event()

    def slow_failing_compile(*args, **kwargs):
        in_regression.set()
        assert allow_finish.wait(timeout=5)
        return SimpleNamespace(ok=False, obj=b"", log="forced regression failure")

    monkeypatch.setattr(net, "_compile", slow_failing_compile)
    result_box: list[str] = []
    worker = threading.Thread(
        target=lambda: result_box.append(net.rename_symbols(agent, slug, [("D_00110004", "g_inner")]))
    )
    worker.start()
    try:
        assert in_regression.wait(timeout=5)
        assert net.symbols(pid).name_at(inner_addr) == ("D_00110000", 4)
        during = net.structs(proj)
        assert struct_fields(during, (structs.GLOBAL, data_addr)) == {4: ("s32", 1)}
        assert during.type_of((structs.GLOBAL, inner_addr)) is None
    finally:
        allow_finish.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert result_box and result_box[0].startswith("❌ REJECTED"), result_box

    # Unrelated split drops _xrefs and reuses _facts_cache for unchanged functions: global stays 0x110000 +4.
    net._cut(proj, net._function("func_00100500", slug), split_addr + 16, "func_00100510",
             net.symbols(pid), None, "split", "unrelated cut")
    after_split = net.structs(proj)
    assert struct_fields(after_split, (structs.GLOBAL, data_addr)) == {4: ("s32", 1)}
    assert after_split.type_of((structs.GLOBAL, inner_addr)) is None

    # 2. Verify regression_test passes the trial table directly to _evaluate and _target_obj (without mutating
    # symbols()), even if structs() is invoked during the judge callback before the rename is rejected.
    net._invalidate_facts(pid)
    monkeypatch.setattr(net, "_compile", lambda *a, **k: SimpleNamespace(ok=True, obj=b"fake-obj", log=""))
    real_console = net.console(proj)
    seen_link_syms = []
    seen_target_syms = []

    class ProbeConsole:
        def __getattr__(self, name):
            return getattr(real_console, name)

        def link_function(self, obj, name, target, syms, read):
            seen_link_syms.append((syms.resolve("g_inner"), syms.name_at(inner_addr)))
            assert net.symbols(pid).name_at(inner_addr) == ("D_00110000", 4)
            # Trigger structs() right inside the judge pass while the trial rename is in flight.
            in_judge = net.structs(proj)
            assert struct_fields(in_judge, (structs.GLOBAL, data_addr)) == {4: ("s32", 1)}
            # Return candidate with exact=None so regression_test exercises _target_obj(..., symbols) too.
            cand = SimpleNamespace(fingerprint=lambda: b"cand-mismatch")
            return SimpleNamespace(candidate=cand, exact=None, problems=[])

        def target_object(self, fn, cfg, syms):
            seen_target_syms.append((syms.resolve("g_inner"), syms.name_at(inner_addr)))
            return SimpleNamespace(cpu="", fingerprint=lambda: b"want-different")

    monkeypatch.setattr(net, "console", lambda _proj: ProbeConsole())
    rejected = net.rename_symbols(agent, slug, [("D_00110004", "g_inner")])
    assert rejected.startswith("❌ REJECTED"), rejected
    assert seen_link_syms == [(inner_addr, ("g_inner", 0))]
    assert seen_target_syms == [(inner_addr, ("g_inner", 0))]

    # After another unrelated split, _facts_cache still reflects the real symbol table (0x110000 +4).
    net._cut(proj, net._function("func_00100510", slug), split_addr + 32, "func_00100520",
             net.symbols(pid), None, "split", "second unrelated cut")
    after_second_split = net.structs(proj)
    assert struct_fields(after_second_split, (structs.GLOBAL, data_addr)) == {4: ("s32", 1)}
    assert after_second_split.type_of((structs.GLOBAL, inner_addr)) is None

    # 3. When the trial rename succeeds (judged against the trial symbols), _invalidate_facts switches structs()
    # to the committed new boundary (0x110004 +0).
    class MatchingConsole(ProbeConsole):
        def link_function(self, obj, name, target, syms, read):
            ok = syms.resolve("g_inner") == inner_addr
            return SimpleNamespace(candidate=SimpleNamespace(), exact=ok, problems=[])

    monkeypatch.setattr(net, "console", lambda _proj: MatchingConsole())
    accepted = net.rename_symbols(agent, slug, [("D_00110004", "g_inner")])
    assert accepted.startswith("✅"), accepted
    after_accept = net.structs(proj)
    assert struct_fields(after_accept, (structs.GLOBAL, inner_addr)) == {0: ("s32", 1)}
    assert after_accept.type_of((structs.GLOBAL, data_addr)) is None


def test_apply_remote_layout_and_extend_to_saved_invalidate_facts_and_bump_gen(tmp_path):
    code_short = mips_code(mips_i(LW, A0, V0, 4), JR_RA, NOP)
    code_long = mips_code(mips_i(LW, A0, V0, 4), mips_i(LH, A0, V0, 8), JR_RA, NOP)
    rom = bytearray(0x2000)
    rom[0:len(code_long)] = code_long
    funcs = [("func_00100000", 0x100000, 0, code_short, [])]
    net, pid, slug = _rom_net(tmp_path, funcs, rom_bytes=bytes(rom))
    proj = net.project_row(slug)

    # Part A: apply_remote_layout drops _facts_cache & _xrefs and bumps _layout_gen.
    assert net.structs(proj) is not None
    assert pid in net._facts_cache and pid in net._xrefs
    gen_before = net._layout_gen.get(pid, 0)
    net.apply_remote_layout(slug, [], [{"name": "g_remote", "address": 0x101000, "size": 4, "kind": "data"}])
    assert pid not in net._facts_cache
    assert pid not in net._xrefs
    assert net._layout_gen[pid] == gen_before + 1

    # Part B: _extend_to_saved drops _facts_cache, _xrefs, _ops and bumps _layout_gen.
    assert net.structs(proj) is not None
    assert net.classes(proj) is not None
    gen_before = net._layout_gen.get(pid, 0)

    class ExtendConsole(Console):
        id = "ps2"
        name = "PlayStation 2"
        arch = "mips"
        mode = consoles.ROM

        def function_at(self, rom_bytes, addr, limit, name, exact=False):
            size = limit - addr
            raw = rom_bytes[addr - 0x100000:addr - 0x100000 + size]
            lines = [
                split.AsmLine(addr - 0x100000 + 4 * k, addr + 4 * k, w, "nop", "")
                for k, w in enumerate(struct.unpack(f"<{len(raw) // 4}I", raw))
            ]
            fn = split.RomFunction(name, addr, size, "code", lines, tmp_path / "ext.s")
            fn.rom = addr - 0x100000
            return fn

    row = net._function("func_00100000", slug)
    local = {row["id"]: row}
    by_vram = {row["vram"]: [row]}
    extended = net._extend_to_saved(
        proj, ExtendConsole(), {"name": "func_00100000", "vram": 0x100000, "size": len(code_long)},
        row, local, by_vram, lambda *_: None,
    )
    assert extended is True
    assert pid not in net._facts_cache
    assert pid not in net._xrefs
    assert pid not in net._ops
    assert net._layout_gen[pid] == gen_before + 1


def test_reimport_clears_scan_and_facts_caches_and_bumps_gen(tmp_path, monkeypatch):
    funcs = [("func_00100000", 0x100000, 0, mips_code(mips_i(LW, A0, V0, 4), JR_RA, NOP), [])]
    net, pid, slug = _rom_net(tmp_path, funcs)
    proj = net.project_row(slug)
    assert net.classes(proj) is not None
    assert net.structs(proj) is not None
    assert pid in net._scan_cache and pid in net._facts_cache
    gen_before = net._layout_gen.get(pid, 0)

    game = tmp_path / "new.elf"
    game.write_bytes(b"\x00" * 64)

    class ReimportConsole(Console):
        id = "ps2"
        name = "PlayStation 2"
        arch = "mips"
        mode = consoles.ROM

        def read_game(self, file, name):
            return Picked("ps2", b"\x00" * 64, "new.elf", {
                "title": "New Game", "size": 64, "game_code": "TEST", "region": "US",
                "compiler_guess": "EEGCC", "sha1": "new-sha1",
            }, False)

        def default_compiler(self, info, guess):
            return "ee-gcc-3.2"

        def default_flags(self, toolchain, gp):
            return ["-O2"]

    console = ReimportConsole()
    monkeypatch.setattr("decompnet.app.engine.importing.consoles.identify", lambda _: console)
    net.console = lambda _: console
    line = split.AsmLine(0, 0x100000, 0x03E00008, "jr", "ra")
    reimported_fn = split.RomFunction("func_00100000", 0x100000, 4, "code", [line], tmp_path / "f.s")
    monkeypatch.setattr(
        "decompnet.app.engine.importing.split.split_rom",
        lambda *a, **k: split.SplitResult([reimported_fn], [], [split.Segment("code", 0, 64, 0x100000)], {}, None, "", ""),
    )

    net.reimport_rom(slug, game, confirmed=True, log=lambda *_: None)
    assert pid not in net._scan_cache
    assert pid not in net._facts_cache
    assert pid not in net._xrefs
    assert net._layout_gen[pid] == gen_before + 1


def test_remove_project_clears_recovery_caches_and_prevents_id_reuse_poisoning(tmp_path):
    funcs = [("func_00100000", 0x100000, 0, mips_code(mips_i(LW, A0, V0, 4), JR_RA, NOP), [])]
    net, pid, slug = _rom_net(tmp_path, funcs)
    proj = net.project_row(slug)
    assert net.classes(proj) is not None
    assert net.structs(proj) is not None
    net._invalidate_facts(pid)
    assert net.structs(proj) is not None
    assert pid in net._scan_cache and pid in net._facts_cache and pid in net._layout_gen

    assert net.remove_project(slug) == 1
    assert pid not in net._scan_cache
    assert pid not in net._facts_cache
    assert pid not in net._layout_gen
    assert pid not in net._xrefs

    # Re-inserting a fresh project that reuses the same SQLite project id sees clean caches.
    cfg = {
        "kind": "rom", "platform": "ps2", "big_endian": False, "gp": 0,
        "rom": {"file": "game.elf", "program": "game.elf", "sha1": "fresh"},
        "segments": [{"name": "code", "rom_start": 0, "rom_end": 0x1000, "vram": 0x100000}],
        "compiler": {"toolchain": "ee-gcc-3.2", "flags": ["-O2"], "timeout": 20},
    }
    fresh_code = mips_code(mips_i(LH, A0, V0, 0x1C), JR_RA, NOP)
    with net.store.tx() as db:
        new_pid = db.execute(
            "INSERT INTO projects(id, slug, name, root, arch, big_endian, config) VALUES(?, 'game2', 'G2', ?, 'mips', 0, ?)",
            (pid, str(tmp_path / "game"), json.dumps(cfg)),
        ).lastrowid
        db.execute(
            "INSERT INTO functions(project_id, name, size, n_insns, target, relocs, asm, unit, vram, rom_offset, status) "
            "VALUES(?, 'func_00100000', ?, 3, ?, '[]', 'nop', 'code', ?, 0, 'open')",
            (new_pid, len(fresh_code), fresh_code, 0x100000),
        )
    assert new_pid == pid
    st = net.structs(net.project_row("game2"))
    assert struct_fields(st, (structs.ARGUMENT, 0x100000, 0)) == {0x1C: ("s16", 1)}


# ---------------------------------------------------------------------------
# 6. Stale write-back guard (both _scans and _facts)
# ---------------------------------------------------------------------------

def test_stale_writeback_guard_blocks_scan_and_facts_writes_on_gen_bump_or_drop(tmp_path, monkeypatch):
    funcs = [("func_00100000", 0x100000, 0, mips_code(mips_i(LW, A0, V0, 4), JR_RA, NOP), [])]
    net, pid, slug = _rom_net(tmp_path, funcs)
    proj = net.project_row(slug)
    real_scan = classes.scan

    # A. Mid-scan _layout_gen bump during classes() prevents stale write-back into _scan_cache.
    def bump_during_scan(code_bytes, relocs, be):
        with net._layout_lock:
            net._layout_gen[pid] = net._layout_gen.get(pid, 0) + 1
        return real_scan(code_bytes, relocs, be)

    monkeypatch.setattr(classes, "scan", bump_during_scan)
    assert net.classes(proj) is not None
    assert net._scan_cache.get(pid) == {}
    assert "classes" not in net._xrefs[pid]

    # B. Mid-scan cache pop (remove_project / reimport) prevents resurrecting _scan_cache[pid].
    net._xrefs.pop(pid, None)

    def pop_during_scan(code_bytes, relocs, be):
        with net._layout_lock:
            net._scan_cache.pop(pid, None)
        return real_scan(code_bytes, relocs, be)

    monkeypatch.setattr(classes, "scan", pop_during_scan)
    assert net.classes(proj) is not None
    assert pid not in net._scan_cache

    # C. Mid-extract _layout_gen bump during structs() prevents stale write-back into _facts_cache.
    real_read_facts = mips_fields.read_facts

    def install_field_hook(hook):
        monkeypatch.setattr("decompnet.arch.get", lambda name: SimpleNamespace(
            features=frozenset({"classes", "structs", "boundaries"}),
            field_accesses=hook,
        ))

    def bump_during_extract(addr, code_bytes, relocs, *, big_endian=False, datum):
        with net._layout_lock:
            net._layout_gen[pid] = net._layout_gen.get(pid, 0) + 1
        return real_read_facts(addr, code_bytes, relocs, big_endian=big_endian, datum=datum)

    net._xrefs.pop(pid, None)
    install_field_hook(bump_during_extract)
    assert net.structs(proj) is not None
    assert net._facts_cache.get(pid) == {}
    assert "structs" not in net._xrefs[pid]

    # D. Mid-extract cache pop prevents resurrecting _facts_cache[pid].
    def pop_during_extract(addr, code_bytes, relocs, *, big_endian=False, datum):
        with net._layout_lock:
            net._facts_cache.pop(pid, None)
        return real_read_facts(addr, code_bytes, relocs, big_endian=big_endian, datum=datum)

    net._xrefs.pop(pid, None)
    install_field_hook(pop_during_extract)
    assert net.structs(proj) is not None
    assert pid not in net._facts_cache

    # E. Pre-scan/pre-extract invalidation AFTER classes()/structs() captures (gen, cache) never overwrites
    # the newer generation's cache entries.
    sentinel_scan = {(0x100000, 0, 1): (b"tok-new", real_scan(funcs[0][3], [], False))}
    sentinel_facts = {(0x100000, 0, 1): (b"tok-new", structs.Facts())}
    real_corpus = net._corpus

    def swap_scan_during_corpus(project_id):
        with net._layout_lock:
            net._layout_gen[project_id] = 10
            net._scan_cache[project_id] = sentinel_scan
        return real_corpus(project_id)

    net._xrefs.pop(pid, None)
    net._scan_cache.pop(pid, None)
    net._layout_gen[pid] = 9
    monkeypatch.setattr(classes, "scan", real_scan)
    monkeypatch.setattr(net, "_corpus", swap_scan_during_corpus)
    assert net.classes(proj) is not None
    assert net._scan_cache[pid] is sentinel_scan

    def swap_facts_during_corpus(project_id):
        with net._layout_lock:
            net._layout_gen[project_id] = 10
            net._facts_cache[project_id] = sentinel_facts
        return real_corpus(project_id)

    net._xrefs.pop(pid, None)
    net._facts_cache.pop(pid, None)
    net._layout_gen[pid] = 9
    install_field_hook(lambda addr, code_bytes, relocs, *, big_endian=False, datum: real_read_facts(
        addr, code_bytes, relocs, big_endian=big_endian, datum=datum
    ))
    monkeypatch.setattr(net, "_corpus", swap_facts_during_corpus)
    assert net.structs(proj) is not None
    assert net._facts_cache[pid] is sentinel_facts


# ---------------------------------------------------------------------------
# 7. Overlay duplicate-vram safety
# ---------------------------------------------------------------------------

def test_overlay_duplicate_vram_never_collides_or_poisons_caches(tmp_path, monkeypatch):
    """Two overlays sharing the same vram at different rom_offsets get distinct cache keys:
    neither evicts the other, editing one only re-extracts that overlay, and removing one
    keeps the remaining overlay's own facts and scan intact."""
    shared_vram = 0x100000
    ovl_a_code = mips_code(mips_i(LW, A0, V0, 4), JR_RA, NOP)    # arg0+0x04 s32
    ovl_b_code = mips_code(mips_i(LH, A0, V0, 0x18), JR_RA, NOP)  # arg0+0x18 s16
    ovl_a_v2 = mips_code(mips_i(LWC1, A0, 0, 0x0C), JR_RA, NOP)   # arg0+0x0C f32

    segments = [
        {"name": "ovl_a", "rom_start": 0x1000, "rom_end": 0x2000, "vram": shared_vram},
        {"name": "ovl_b", "rom_start": 0x2000, "rom_end": 0x3000, "vram": shared_vram},
    ]
    net, pid, slug = _rom_net(
        tmp_path,
        [
            ("ovl_a_fn", shared_vram, 0x1000, ovl_a_code, []),
            ("ovl_b_fn", shared_vram, 0x2000, ovl_b_code, []),
        ],
        segments=segments,
    )
    proj = net.project_row(slug)

    scan_codes = []
    real_scan = classes.scan
    monkeypatch.setattr(classes, "scan", lambda c, r, be: (scan_codes.append(c), real_scan(c, r, be))[1])

    fact_codes = []
    real_read_facts = mips_fields.read_facts

    def spy_read_facts(addr, code_bytes, relocs, **kwargs):
        fact_codes.append(code_bytes)
        return real_read_facts(addr, code_bytes, relocs, **kwargs)

    monkeypatch.setattr("decompnet.arch.get", lambda name: SimpleNamespace(
        features=frozenset({"classes", "structs", "boundaries"}),
        field_accesses=spy_read_facts,
    ))

    # 1. Cold build extracts both overlays into distinct cache entries.
    assert net.classes(proj) is not None
    assert net.structs(proj) is not None
    assert len(net._scan_cache[pid]) == 2
    assert len(net._facts_cache[pid]) == 2
    assert scan_codes == [ovl_a_code, ovl_b_code]
    assert fact_codes == [ovl_a_code, ovl_b_code]

    # Remember Overlay B's cached scan and Facts object identities.
    ovl_b_row = net._function("ovl_b_fn", slug)
    ovl_b_key = (shared_vram, 0x2000, ovl_b_row["id"])
    ovl_b_scan = net._scan_cache[pid][ovl_b_key][1]
    ovl_b_facts = net._facts_cache[pid][ovl_b_key][1]

    # 2. Second build with nothing changed (after dropping _xrefs): 0 re-scans and 0 re-extractions!
    scan_codes.clear()
    fact_codes.clear()
    net._xrefs.pop(pid, None)
    assert net.classes(proj) is not None
    assert net.structs(proj) is not None
    assert scan_codes == [] and fact_codes == []

    # 3. Updating ONLY Overlay A's bytes re-extracts ONLY Overlay A; Overlay B keeps its cached objects.
    with net.store.tx() as db:
        db.execute("UPDATE functions SET target=?, size=? WHERE project_id=? AND name='ovl_a_fn'",
                   (ovl_a_v2, len(ovl_a_v2), pid))
    net._xrefs.pop(pid, None)
    assert net.classes(proj) is not None
    assert net.structs(proj) is not None
    assert scan_codes == [ovl_a_v2]
    assert fact_codes == [ovl_a_v2]
    assert net._scan_cache[pid][ovl_b_key][1] is ovl_b_scan
    assert net._facts_cache[pid][ovl_b_key][1] is ovl_b_facts

    # 4. Removing Overlay B leaves Overlay A's OWN cached facts (0x0C f32), never Overlay B's (0x18 s16)!
    scan_codes.clear()
    fact_codes.clear()
    with net.store.tx() as db:
        db.execute("DELETE FROM functions WHERE id=?", (ovl_b_row["id"],))
    net._xrefs.pop(pid, None)
    assert net.classes(proj) is not None
    st_only_a = net.structs(proj)
    assert scan_codes == [] and fact_codes == []
    assert len(net._scan_cache[pid]) == 1 and len(net._facts_cache[pid]) == 1
    assert struct_fields(st_only_a, (structs.ARGUMENT, shared_vram, 0)) == {0x0C: ("f32", 1)}
