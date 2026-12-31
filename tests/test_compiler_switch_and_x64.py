"""Regression tests for Windows-safe atomic writes, batched whole-game/range compiler switching,
and linear-time x64 gap sweeping."""

from __future__ import annotations

import json
import os
import re
import struct
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from decompnet import consoles
from decompnet.app.engine import RomNetwork
from decompnet.consoles import Compiler
from decompnet.consoles.gc_wii import scratch as gc_scratch
from decompnet.consoles.nds import scratch as nds_scratch
from decompnet.consoles.pc import scratch as pc_scratch
from decompnet.forks import project as fork_project
from decompnet.forks.project import ForkProject, Unit, replace_file, write_whole
from decompnet.network import NetworkError


def test_replace_file_retries_transient_windows_locks_and_propagates_other_errors(tmp_path, monkeypatch):
    """Windows raises PermissionError (WinError 5) or sharing violation (WinError 32) when another reader or
    scanner briefly holds the target file open; replace_file retries those and raises other OSErrors at once."""
    dst = tmp_path / "file_compilers.json"
    dst.write_text("{}\n", encoding="utf-8")
    real_replace = os.replace
    sleeps: list[float] = []
    attempts = {"n": 0}

    def flaky_replace(src, target):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise PermissionError(13, "Access is denied")
        if attempts["n"] == 3:
            err = OSError(13, "Sharing violation")
            err.winerror = 32
            raise err
        return real_replace(src, target)

    monkeypatch.setattr(fork_project.os, "replace", flaky_replace)
    monkeypatch.setattr(fork_project.time, "sleep", sleeps.append)

    write_whole(dst, '{"src/a.cpp": "11.0"}\n')
    assert json.loads(dst.read_text(encoding="utf-8")) == {"src/a.cpp": "11.0"}
    assert attempts["n"] == 4 and len(sleeps) == 3
    assert list(tmp_path.glob("*.tmp")) == []

    # Non-transient OSErrors (neither PermissionError nor WinError 32) fail immediately without sleeping.
    sleeps.clear()
    src = tmp_path / "missing.tmp"
    monkeypatch.setattr(fork_project.os, "replace", lambda s, d: (_ for _ in ()).throw(FileNotFoundError("gone")))
    with pytest.raises(FileNotFoundError):
        replace_file(src, dst)
    assert sleeps == []


def test_pc_and_nds_file_compilers_use_write_whole_and_batch_writes(tmp_path, monkeypatch):
    """PC, NDS and GC/Wii each update multiple source files' compilers in one atomic write_whole call."""
    writes: list[Path] = []
    real_write = fork_project.write_whole

    def spy_write(path: Path, text: str, **kw) -> None:
        writes.append(path)
        real_write(path, text, **kw)

    monkeypatch.setattr(pc_scratch, "write_whole", spy_write)
    monkeypatch.setattr(nds_scratch, "write_whole", spy_write)
    monkeypatch.setattr(gc_scratch, "write_whole", spy_write)

    # PC
    pc_root = tmp_path / "pc"
    (pc_root / "config" / "game").mkdir(parents=True)
    (pc_root / "config" / "game" / "file_compilers.json").write_text("{}\n", encoding="utf-8")
    (pc_root / ".decomp.wtf.json").write_text(json.dumps({"version": "game", "compiler": "MSVC/14.16-x64"}))
    pc_fp = ForkProject(pc_root)
    writes.clear()
    changed = consoles.get("pc").set_file_compilers(
        pc_fp,
        {"src/auto/a.cpp": "MSVC/own-17.0.50522-x64", "src/auto/b.cpp": "MSVC/own-17.0.50522-x64"},
    )
    assert changed == ["config/game/file_compilers.json"] and len(writes) == 1
    assert pc_scratch.file_compilers(pc_root, "game") == {
        "src/auto/a.cpp": "own-17.0.50522-x64",
        "src/auto/b.cpp": "own-17.0.50522-x64",
    }

    # NDS
    nds_root = tmp_path / "nds"
    (nds_root / "config" / "adqe" / "arm9").mkdir(parents=True)
    (nds_root / "config" / "adqe" / "arm9" / "file_compilers.json").write_text("{}\n", encoding="utf-8")
    (nds_root / ".decomp.wtf.json").write_text(json.dumps({"version": "adqe", "compiler": "DS/2.0/sp1p5"}))
    nds_fp = ForkProject(nds_root)
    writes.clear()
    changed = consoles.get("nds").set_file_compilers(
        nds_fp,
        {"src/auto/a.c": "DS/1.2/sp4", "src/auto/b.c": "DS/1.2/sp4"},
    )
    assert changed == ["config/adqe/arm9/file_compilers.json"] and len(writes) == 1
    assert nds_scratch.file_compilers(nds_root, "adqe") == {
        "src/auto/a.c": "1.2/sp4",
        "src/auto/b.c": "1.2/sp4",
    }

    # GameCube / Wii
    gc_root = tmp_path / "gc"
    gc_root.mkdir()
    (gc_root / ".decomp.wtf.json").write_text(
        json.dumps({"created": "from scratch", "version": "GALE01", "compiler": "GC/1.3.2"})
    )
    (gc_root / "configure.py").write_text(
        'config.linker_version = "GC/1.3.2"\n'
        'config.src_dir = "src"\n'
        'config.libs = [\n'
        '    {\n'
        '        "lib": "game",\n'
        '        "mw_version": config.linker_version,\n'
        '        "objects": [\n'
        '            Object(NonMatching, "auto/a.c"),\n'
        '            Object(NonMatching, "auto/b.c"),\n'
        '        ],\n'
        '    },\n'
        ']\n',
        encoding="utf-8",
    )
    gc_fp = ForkProject(gc_root)
    writes.clear()
    changed = consoles.get("gc").set_file_compilers(
        gc_fp,
        {"src/auto/a.c": "GC/1.2.5", "src/auto/b.c": "GC/1.2.5"},
    )
    assert changed == ["configure.py"] and len(writes) == 1
    assert gc_scratch.object_compiler(gc_root, "src", "src/auto/a.c") == "GC/1.2.5"
    assert gc_scratch.object_compiler(gc_root, "src", "src/auto/b.c") == "GC/1.2.5"


def test_set_compiler_everywhere_batches_writes_builds_and_commits_and_reverts_only_broken(tmp_path, monkeypatch):
    """Whole-game compiler switch writes the map once, builds in one batch, reverts only files that fail to
    compile or regress a matched function, and makes a single commit instead of one per source file."""
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "build").mkdir()
    sources = ["src/matched_ok.cpp", "src/matched_regresses.cpp", "src/unmatched_ok.cpp", "src/unmatched_fails.cpp"]
    units = []
    for s in sources:
        (root / s).write_text("// stub\n", encoding="utf-8")
        name = Path(s).stem
        base = root / "build" / f"{name}.obj"
        base.write_bytes(b"obj")
        units.append(Unit(name=name, source=s, target=base, base=base, complete=False, scratch=None))

    net = RomNetwork(tmp_path / "app.db", tmp_path)
    with net.store.tx() as db:
        db.execute("INSERT INTO projects(slug,name,description,arch,big_endian,root,config) VALUES(?,?,?,?,?,?,?)",
                   ("bigpc", "BigPC", "", "x86", 0, str(root),
                    json.dumps({"kind": "fork", "platform": "pc", "ready": True, "compiler": "MSVC/14.16-x64"})))
        pid = db.execute("SELECT id FROM projects WHERE slug='bigpc'").fetchone()["id"]
        db.execute("INSERT INTO functions(project_id,name,vram,size,unit,status) VALUES(?,?,?,?,?,?)",
                   (pid, "fn_ok", 0x1000, 16, "matched_ok", "matched"))
        db.execute("INSERT INTO functions(project_id,name,vram,size,unit,status) VALUES(?,?,?,?,?,?)",
                   (pid, "fn_bad", 0x2000, 16, "matched_regresses", "matched"))

    OLD, NEW = "MSVC/14.16-x64", "MSVC/own-17.0.50522-x64"
    file_map = {s: OLD for s in sources}
    batch_writes: list[dict[str, str]] = []
    build_calls: list[list[str]] = []
    commits: list[tuple[list[str], str]] = []
    owned: list[tuple[str, list[str]]] = []

    class FakeFP:
        def __init__(self):
            self.root = root
            self.home = None
            self.manifest = {"version": "game", "compiler": OLD}

        def units(self):
            return list(units)

        def units_for(self, source: str):
            return [u for u in units if u.source == source]

        def build_units(self, batch):
            build_calls.append([u.name for u in batch])
            out = []
            for u in batch:
                if u.name == "unmatched_fails" and file_map[u.source] == NEW:
                    out.append((False, "error C2065: undeclared"))
                else:
                    out.append((True, ""))
            return out

        def diff(self, unit, _sym):
            comp = file_map[unit.source]
            if unit.name == "matched_ok":
                scores = {"fn_ok": 100.0}
            elif unit.name == "matched_regresses":
                scores = {"fn_bad": 100.0 if comp == OLD else 80.0}
            else:
                scores = {f"fn_{unit.name}": 0.0}
            return SimpleNamespace(unit_scores=scores)

    fake_fp = FakeFP()
    pc_cls = type(consoles.get("pc"))
    monkeypatch.setattr(net.forks, "get",
                        lambda slug: (row := net.project_row(slug), fake_fp, json.loads(row["config"])))
    monkeypatch.setattr(pc_cls, "project_compilers", lambda self, fp: [Compiler(OLD, "2017"), Compiler(NEW, "2012")])
    monkeypatch.setattr(pc_cls, "file_compiler", lambda self, fp, s: OLD if not s else file_map[s])
    monkeypatch.setattr(pc_cls, "set_file_compilers",
                        lambda self, fp, changes: (batch_writes.append(dict(changes)), file_map.update(changes)) and ["config/game/file_compilers.json"])
    monkeypatch.setattr(pc_cls, "set_own_compiler",
                        lambda self, fp, c, srcs: owned.append((c, list(srcs))) or ["config/game/file_compilers.json", "tools/configure.py", ".decomp.wtf.json"])
    monkeypatch.setattr(net.forks, "_commit_paths", lambda proj, fp, paths, msg: commits.append((list(paths), msg)))

    res = net.forks.set_compiler_everywhere("bigpc", NEW, log=lambda *_: None)
    assert res["switched"] == 2 and len(res["stayed"]) == 2
    assert any("fn_bad" in s for s in res["stayed"])
    assert any("unmatched_fails.cpp" in s for s in res["stayed"])
    # Two batch writes (apply all, revert stayed), one commit, and final compiler map preserves only stayed files.
    assert len(batch_writes) == 2 and set(batch_writes[0]) == set(sources)
    assert set(batch_writes[1]) == {"src/matched_regresses.cpp", "src/unmatched_fails.cpp"}
    assert file_map == {
        "src/matched_ok.cpp": NEW,
        "src/unmatched_ok.cpp": NEW,
        "src/matched_regresses.cpp": OLD,
        "src/unmatched_fails.cpp": OLD,
    }
    assert len(commits) == 1 and owned == [(NEW, sorted(sources))]
    # Batched build of all 4 switched units happened in a single build_units call (not 4 separate ones).
    assert any(set(call) == {u.name for u in units} for call in build_calls)


def test_analyse_x64_sweep_scales_linearly_across_many_pdata_gaps():
    """On a 64-bit PE with many .pdata entries, _analyse_x64 shares `starts` across _sweep calls rather than
    rebuilding `set(ordered) - set(data)` per gap and copying `starts` per leaf function."""
    from tests.test_pc import X64_BASE, _tiny_exe64

    n_pdata = 1200
    stride = 0x20  # 8 bytes .pdata function + 8 bytes 0xCC + 3 bytes leaf function + 13 bytes 0xCC
    code = bytearray(n_pdata * stride)
    pdata_entries = bytearray()
    for i in range(n_pdata):
        off = i * stride
        # .pdata function: `sub rsp, 0x28; add rsp, 0x28; ret` (9 bytes)
        code[off:off + 9] = bytes.fromhex("4883ec284883c428c3")
        code[off + 9:off + 16] = b"\xcc" * 7
        # leaf function between .pdata entries: `xor eax, eax; ret` (3 bytes)
        code[off + 16:off + 19] = bytes.fromhex("31c0c3")
        code[off + 19:off + 32] = b"\xcc" * 13
        pdata_entries += struct.pack("<III", 0x1000 + off, 0x1000 + off + 9, 0x2000)

    # Minimal .rdata with a valid 4-byte UNWIND_INFO at +0 and .pdata table right after
    unwind_info = bytes([0x01, 0x04, 0x00, 0x00])  # version 1, no flags, prolog 4, 0 codes
    rdata = unwind_info + bytes(pdata_entries)
    text_rva = 0x1000
    rdata_rva = text_rva + ((len(code) + 0xFFF) & ~0xFFF)
    # Build PE32+ directly with room for big .text and .rdata
    pe_bytes = bytearray(_tiny_exe64(bytes(code), rdata, directories={3: (rdata_rva + 4, len(pdata_entries))}))
    opt = 0x40 + 24
    # Fix .rdata VirtualAddress, SizeOfImage, and UNWIND_INFO RVA inside .pdata entries
    struct.pack_into("<I", pe_bytes, opt + 56, rdata_rva + ((len(rdata) + 0xFFF) & ~0xFFF))
    struct.pack_into("<I", pe_bytes, opt + 0xF0 + 40 + 12, rdata_rva)
    # Patch unwind RVAs in .pdata inside the built image
    pdata_file_off = struct.unpack_from("<I", pe_bytes, opt + 0xF0 + 40 + 20)[0] + 4
    for i in range(n_pdata):
        struct.pack_into("<I", pe_bytes, pdata_file_off + i * 12 + 8, rdata_rva)

    pe = pc_scratch.read_pe(bytes(pe_bytes))
    t0 = time.monotonic()
    funcs = pc_scratch.analyse(pe, [])
    elapsed = time.monotonic() - t0
    addrs = {f.addr - X64_BASE for f in funcs}
    assert len(funcs) == n_pdata * 2
    assert 0x1000 in addrs and 0x1010 in addrs
    assert elapsed < 5.0, f"_analyse_x64 took {elapsed:.2f}s for {n_pdata * 2} functions"


def test_table_end_x64_stops_at_known_starts():
    """When _sweep passes `known=starts` separately from a leaf function's newly discovered `called` set,
    _table_end_x64 still stops at any address in `known`."""
    from tests.test_pc import X64_BASE, _tiny_exe64

    # Two 4-byte RVA entries at 0x1010 pointing into .text (0x1000), followed by a known function start at 0x1014.
    code = bytearray(0x40)
    struct.pack_into("<II", code, 0x10, 0x1000, 0x1000)
    pe = pc_scratch.read_pe(_tiny_exe64(bytes(code)))
    at = X64_BASE + 0x1010
    assert pc_scratch._table_end_x64(pe, at, 4, set()) == at + 8
    assert pc_scratch._table_end_x64(pe, at, 4, set(), {at + 4}) == at + 4


def test_set_compiler_everywhere_route_deduplicates_running_job_per_slug(tmp_path, monkeypatch):
    """Clicking Switch Compiler twice while a whole-game switch is already running returns the active job id
    instead of launching a second concurrent switch on the same project."""
    import threading

    from starlette.testclient import TestClient

    from decompnet.app import server as app_server
    from decompnet.app import window as app_window

    root = tmp_path / "proj"
    root.mkdir()
    net = RomNetwork(tmp_path / "app.db", tmp_path)
    with net.store.tx() as db:
        db.execute("INSERT INTO projects(slug,name,description,arch,big_endian,root,config) VALUES(?,?,?,?,?,?,?)",
                   ("p1", "P1", "", "x86", 0, str(root),
                    json.dumps({"kind": "fork", "platform": "pc", "ready": True, "compiler": "MSVC/14.16-x64"})))

    started, release = threading.Event(), threading.Event()
    calls = {"n": 0}

    def slow_switch(slug, tc, log=print):
        calls["n"] += 1
        started.set()
        release.wait(timeout=5)
        return {"switched": 0, "stayed": []}

    monkeypatch.setattr(net.forks, "set_compiler_everywhere", slow_switch)
    mcp, _, security, _ = app_server.build(net, tmp_path / ".decomp", 6474, "tok")
    app = mcp.streamable_http_app(transport_security=security, host="127.0.0.1")
    client = TestClient(app, base_url="http://127.0.0.1:6474")
    headers = {"User-Agent": f"{app_window.TOKEN_AGENT}tok", "X-Decomp": "1"}
    r1 = client.post("/api/compiler", json={"slug": "p1", "toolchain": "MSVC/14.16-x64"}, headers=headers)
    assert r1.status_code == 200 and started.wait(timeout=3)
    r2 = client.post("/api/compiler", json={"slug": "p1", "toolchain": "MSVC/14.16-x64"}, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["job"] == r1.json()["job"]
    # another compiler isn't the running job's: its answer would say the game was built with this one
    other = client.post("/api/compiler", json={"slug": "p1", "toolchain": "MSVC/7.1"}, headers=headers)
    assert other.status_code == 400 and "being switched to" in other.json()["error"]
    release.set()
    assert calls["n"] == 1



OWN, OTHER = "MSVC/7.1", "MSVC/6.0"


def _switch_project(tmp_path, monkeypatch, count: int, *, matched=(), on_other=(), score=lambda name, version: 100.0):
    """A PC project of `count` source files (u000...) with the console's real compiler files, and a build and a diff
    that go by them: an object holds the version that built it, `score(name, version)` is its function's match %."""
    root = tmp_path / "game"
    for folder in ("src", "build", "tools", "config/game"):
        (root / folder).mkdir(parents=True)
    (root / "config/game/file_compilers.json").write_text(json.dumps({f"src/{n}.cpp": "6.0" for n in on_other}))
    (root / "tools/configure.py").write_text('MSVC_VERSION = "7.1"\n')
    (root / ".decomp.wtf.json").write_text(json.dumps({"version": "game", "compiler": OWN, "platform": "pc"}))
    units = []
    net = RomNetwork(tmp_path / "app.db", tmp_path)
    with net.store.tx() as db:
        db.execute("INSERT INTO projects(slug,name,description,arch,big_endian,root,config) VALUES(?,?,?,?,?,?,?)",
                   ("p", "P", "", "x86", 0, str(root),
                    json.dumps({"kind": "fork", "platform": "pc", "ready": True, "compiler": OWN})))
        for k in range(count):
            name = f"u{k:03}"
            (root / f"src/{name}.cpp").write_text("// stub\n")
            obj = root / f"build/{name}.obj"
            obj.write_text("6.0" if name in on_other else "7.1")
            units.append(Unit(name, obj, obj, f"src/{name}.cpp", False, None))
            db.execute("INSERT INTO functions(project_id,name,vram,size,unit,status,meta,n_insns) VALUES(1,?,?,16,?,?,?,4)",
                       (f"f{name}", 0x1000 + 16 * k, name, "matched" if name in matched else "open",
                        json.dumps({"symbol": f"f{name}"})))

    class Project(ForkProject):
        def units(self):
            return list(units)

        def units_for(self, source):
            return [u for u in units if u.source == source]

        def builds_with(self, unit):
            own = re.search('"(.*)"', (root / "tools/configure.py").read_text())[1]
            return pc_scratch.file_compilers(root, "game").get(unit.source, own)

        def build_units(self, batch):
            for u in batch:
                u.base.write_text(self.builds_with(u))
            return [(True, "")] * len(batch)

        def build_all(self, log=None, failed=None, stopped=None):
            return self.build_units(units)[0]

        def failed_units(self, targets):
            return {u.name for u in units if f"{u.name}.obj" in targets}

        def build_problem(self):
            return None

        def diff(self, unit, symbol):
            return SimpleNamespace(unit_scores={f"f{unit.name}": score(unit.name, unit.base.read_text())})

    fp = Project(root, "pc")
    pc = type(consoles.get("pc"))
    monkeypatch.setattr(net.forks, "get", lambda slug: (row := net.project_row(slug), fp, json.loads(row["config"])))
    monkeypatch.setattr(pc, "project_compilers", lambda self, fp: [Compiler(OWN, "2003"), Compiler(OTHER, "6.0")])
    monkeypatch.setattr(net, "on_match", lambda *a, **k: None)
    return net, fp, units


def _compilers(fp, units) -> list[tuple[str, str]]:
    """(what the app says, what the build uses) for each source file."""
    return [(consoles.get("pc").file_compiler(fp, u.source).removeprefix("MSVC/"), fp.builds_with(u)) for u in units]


@pytest.mark.parametrize("named", ["u005.obj", "build.ninja"])
def test_a_whole_game_build_that_stops_early_keeps_no_file_it_never_built(tmp_path, monkeypatch, named):
    """A big switch's build that ran out of time after one failure, or whose configure step failed (the compiler isn't
    installed), named one target: every other file counted as built, by its old object."""
    net, fp, units = _switch_project(tmp_path, monkeypatch, 80, matched=("u000", "u070"),
                                     score=lambda name, version: 100.0 if version == "7.1" else 50.0)

    def ended(log=None, failed=None, stopped=None):
        failed.append(named)
        return False, "stopped"

    monkeypatch.setattr(fp, "build_all", ended)
    said = net.forks.set_compiler_everywhere("p", OTHER, log=lambda *_: None)
    assert fp.builds_with(units[0]) == fp.builds_with(units[70]) == "7.1"
    assert said["switched"] == (0 if named == "build.ninja" else 77)  # (else: all but the failure and the two matches)


def test_a_big_switch_records_the_first_matches_of_files_that_had_none(tmp_path, monkeypatch):
    """Over 64 files, only those with a match already were measured: the others' new matches stayed open."""
    net, _, _ = _switch_project(tmp_path, monkeypatch, 65)
    net.forks.set_compiler_everywhere("p", OTHER, log=lambda *_: None)
    assert net.store.one("SELECT COUNT(*) AS n FROM functions WHERE status='matched'")["n"] == 65


@pytest.mark.parametrize("locked", ["configure.py", ".decomp.wtf.json"])
def test_a_switch_that_fails_halfway_puts_every_compiler_back(tmp_path, monkeypatch, locked):
    """The project's own compiler is in three files: only the map was put back, so the app named one compiler and the
    build used another, and a file already on the new one lost it."""
    net, fp, units = _switch_project(tmp_path, monkeypatch, 3, matched=("u000", "u002"), on_other=("u002",))
    before, real, refused = _compilers(fp, units), os.replace, []

    def replace(src, dst):
        if Path(dst).name == locked and not refused:
            refused.append(dst)
            raise OSError(28, "No space left on device")
        return real(src, dst)

    monkeypatch.setattr(fork_project.os, "replace", replace)
    with pytest.raises(OSError, match="No space"):
        net.forks.set_compiler_everywhere("p", OTHER, log=lambda *_: None)
    assert _compilers(fp, units) == before == [("7.1", "7.1"), ("7.1", "7.1"), ("6.0", "6.0")]
    assert not net.forks._switch_copy(fp).exists()


def test_a_switch_the_app_was_closed_in_is_put_back_at_the_next_pre_flight(tmp_path, monkeypatch):
    """Closed during the build, the whole game stayed on a compiler nothing had checked."""
    net, fp, units = _switch_project(tmp_path, monkeypatch, 3, matched=("u000",), on_other=("u002",))
    before, undo, build = _compilers(fp, units), net.forks._undo_switch, net.forks._build_units

    def closed(proj, fp, batch):
        for u in batch[:2]:
            u.base.write_text(fp.builds_with(u))  # (it got to these)
        raise KeyboardInterrupt

    monkeypatch.setattr(net.forks, "_build_units", closed)
    monkeypatch.setattr(net.forks, "_baseline", lambda *a: ({"fu000": 100.0}, True))
    monkeypatch.setattr(net.forks, "_undo_switch", lambda *a: False)  # (a closed app undoes nothing)
    with pytest.raises(KeyboardInterrupt):
        net.forks.set_compiler_everywhere("p", OTHER, log=lambda *_: None)
    monkeypatch.setattr(net.forks, "_build_units", build)
    assert _compilers(fp, units) != before and units[0].base.read_text() == "6.0"

    def locked(*_):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(net.forks, "_undo_switch", locked)  # (still locked: the project says so, and tries again)
    assert "couldn't be undone" in net.forks.preflight("p")
    monkeypatch.setattr(net.forks, "_undo_switch", undo)
    assert net.forks.preflight("p") is None
    assert _compilers(fp, units) == before
    assert not net.forks._switch_copy(fp).exists()
    assert [u.base.read_text() for u in units] == ["7.1", "7.1", "6.0"]  # (what a page or a report measures)


@pytest.mark.parametrize("builds", [True, False])
def test_an_undone_switch_leaves_no_object_of_the_other_compiler(tmp_path, monkeypatch, builds):
    """Until the next build a brief or the report measured the refused compiler's objects. One that can't be built is
    missing, which they do say."""
    net, fp, units = _switch_project(tmp_path, monkeypatch, 3, matched=("u000",))
    real, own, calls = fp.build_units, pc_scratch.set_own_compiler, []

    def full(*args):  # (once: the undo has room again)
        monkeypatch.setattr(pc_scratch, "set_own_compiler", own)
        raise OSError(28, "No space")

    monkeypatch.setattr(pc_scratch, "set_own_compiler", full)

    def build(batch):
        calls.append(len(batch))
        return real(batch) if builds or len(calls) <= 2 else [(False, "no")] * len(batch)

    monkeypatch.setattr(fp, "build_units", build)
    with pytest.raises(OSError, match="No space"):
        net.forks.set_compiler_everywhere("p", OTHER, log=lambda *_: None)
    assert [u.base.read_text() if u.base.exists() else None for u in units] == ["7.1" if builds else None] * 3


def test_a_big_switch_whose_build_itself_fails_stops_at_once(tmp_path, monkeypatch):
    """ninja that isn't there, or can't read build.ninja, names no file: each batch of 64 then failed the same way,
    file by file."""
    net, fp, units = _switch_project(tmp_path, monkeypatch, 200)
    before, runs = _compilers(fp, units), []

    def broken(*_, **__):
        runs.append(1)
        return False, "ninja: error: build.ninja:3: expected '='"

    monkeypatch.setattr(fp, "build_all", broken)
    monkeypatch.setattr(fp, "build_units", lambda batch: pytest.fail("built file by file"))
    with pytest.raises(NetworkError, match="build.ninja:3"):
        net.forks.set_compiler_everywhere("p", OTHER, log=lambda *_: None)
    assert _compilers(fp, units) == before and len(runs) == 2  # (the switch's, and the one after its undoing)


def test_a_big_switchs_build_that_ran_out_of_time_with_nothing_named_goes_on_in_batches(tmp_path, monkeypatch):
    net, fp, units = _switch_project(tmp_path, monkeypatch, 65)

    def ended(log=None, failed=None, stopped=None):
        stopped.append(True)
        return False, "stopped: the build didn't finish"

    monkeypatch.setattr(fp, "build_all", ended)
    assert net.forks.set_compiler_everywhere("p", OTHER, log=lambda *_: None)["switched"] == 65


def test_one_files_switch_is_put_back_after_an_error_or_a_quit(tmp_path, monkeypatch):
    """Settings' "only for these ranges" with one file in them had none of the bigger switch's care."""
    net, fp, units = _switch_project(tmp_path, monkeypatch, 2, matched=("u000",))
    before, real = _compilers(fp, units), fp.build_units
    undo = net.forks._undo_switch

    def closed(batch):
        raise KeyboardInterrupt

    monkeypatch.setattr(net.forks, "_baseline", lambda *a: ({"fu000": 100.0}, True))
    monkeypatch.setattr(fp, "build_units", closed)
    monkeypatch.setattr(net.forks, "_undo_switch", lambda *a: False)  # (a closed app undoes nothing)
    with pytest.raises(KeyboardInterrupt):
        net.forks.set_file_compiler_by_hand("p", "src/u000.cpp", OTHER)
    assert _compilers(fp, units) != before
    monkeypatch.setattr(net.forks, "_undo_switch", undo)
    monkeypatch.setattr(fp, "build_units", real)
    assert net.forks.preflight("p") is None and _compilers(fp, units) == before

    monkeypatch.setattr(fp, "diff", lambda *a: (_ for _ in ()).throw(OSError("objdiff is gone")))
    with pytest.raises(OSError, match="objdiff is gone"):
        net.forks.set_file_compiler_by_hand("p", "src/u000.cpp", OTHER)
    assert _compilers(fp, units) == before and units[0].base.read_text() == "7.1"
    assert not net.forks._switch_copy(fp).exists()


def test_an_installs_manifest_and_a_projects_configure_wait_for_a_short_windows_lock(tmp_path, monkeypatch):
    """Both moved their new file over the old one with one try: a reader's or scanner's lock failed the install, and
    the configure step, with it the whole build."""
    from decompnet import toolchains

    real, refused = os.replace, []

    def replace(src, dst):
        if str(dst) not in refused:
            refused.append(str(dst))
            raise PermissionError(13, "Access is denied")
        return real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    toolchains._write_manifest(tmp_path, {"id": "x"})
    assert json.loads((tmp_path / toolchains.MANIFEST).read_text()) == {"id": "x"}
    for console in ("pc", "ps4"):  # (their configure.py is a script that runs whole when imported: its function alone)
        text = (Path(consoles.__file__).parent / console / "project_template/tools/configure.py").read_text(encoding="utf-8")
        space = {"os": os, "time": time}
        exec(text[text.index("def replace_file("):].split("\n\n\n")[0], space)
        (tmp_path / "new").write_text(console)
        space["replace_file"](str(tmp_path / "new"), str(tmp_path / console))
        assert (tmp_path / console).read_text() == console
        assert not re.search(r"os\.replace\((?!src, dst)", text)
