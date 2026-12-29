"""Issue #400: resume an existing project-mode folder (GameCube, Wii, DS, PC, Xbox, PS4, or a public decomp fork)
when decomp.db is missing or on another machine, via Open a saved project, without copying or overwriting files."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from decompnet.app import saves
from decompnet.app.engine import RomNetwork
from decompnet.app.forkengine import ForkEngine
from decompnet.app.server import build
from decompnet.forks.project import STATE, ForkError, ForkProject
from decompnet.network import NetworkError

from .test_app_server import PORT, SECRET, WINDOW

HEADERS = {"X-Decomp": "1"}
SAMPLE_SOURCE = "int clamp_val(int x) {\n    return x < 0 ? 0 : x;\n}\n"


def _make_scratch_project(root: Path, *, platform: str, version: str, compiler: str, game_rel: str,
                          title: str = "Demo Title", with_objdiff: bool = True, with_game: bool = True,
                          with_targets: bool = True) -> Path:
    """Create a realistic offline project-mode folder for any PROJECT-mode console (no game bytes, no tools)."""
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "main.c").write_text(SAMPLE_SOURCE, encoding="utf-8")
    (root / "README.md").write_text(f"# {title} ({version}) decompilation\n\nStarted from scratch.\n", encoding="utf-8")
    if with_game:
        game = root / game_rel
        game.parent.mkdir(parents=True, exist_ok=True)
        game.write_bytes(b"fake-game-placeholder")
    (root / ".decomp.wtf.json").write_text(json.dumps({
        "created": "from scratch",
        "platform": platform,
        "version": version,
        "compiler": compiler,
        "game": {"what": "your copy of the game", "path": game_rel, "sha1": "a" * 40},
        "setup": [["python", "configure.py"], ["ninja"]],
    }, indent=2), encoding="utf-8")
    if with_objdiff:
        target = root / "build" / version / "main.o"
        if with_targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"fake-obj")
        (root / "objdiff.json").write_text(json.dumps({
            "custom_make": "ninja",
            "units": [{
                "name": "main",
                "target_path": f"build/{version}/main.o",
                "base_path": f"build/{version}/src_main.o",
                "metadata": {"source_path": "src/main.c"},
            }],
        }, indent=2), encoding="utf-8")
    return root


def _fake_report() -> dict:
    return {
        "measures": {
            "matched_code": 32,
            "total_code": 64,
            "matched_code_percent": 50.0,
            "matched_functions": 1,
            "total_functions": 2,
        },
        "units": [{
            "name": "main",
            "measures": {"matched_code": 32, "total_code": 64, "matched_data": 0, "total_data": 0},
            "functions": [
                {"name": "clamp_val", "size": 32, "fuzzy_match_percent": 100.0,
                 "metadata": {"virtual_address": 0x80001000}},
                {"name": "open_fn", "size": 32, "fuzzy_match_percent": 40.0,
                 "metadata": {"virtual_address": 0x80001020}},
            ],
        }],
    }


def _client(tmp_path: Path, net: RomNetwork) -> TestClient:
    home = tmp_path / "server-home"
    (home / ".decomp").mkdir(parents=True, exist_ok=True)
    mcp, _, security, _ = build(net, home / ".decomp", PORT, SECRET)
    return TestClient(mcp.streamable_http_app(transport_security=security, host="127.0.0.1"),
                      base_url=f"http://127.0.0.1:{PORT}", headers=WINDOW)


def _wait_job(client: TestClient, job_id: str) -> dict:
    for _ in range(200):
        job = client.get("/api/job", params={"id": job_id}).json()
        if job["state"] != "running":
            return job
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish")


@pytest.mark.parametrize("platform,expected_id,version,compiler,game_rel", [
    ("gc", "gc", "GCDE01", "GC/1.3.2", "orig/GCDE01/sys/main.dol"),
    ("wii", "wii", "WIID01", "Wii/1.1", "orig/WIID01/game.iso"),
    ("nds", "nds", "ADQE", "DS/1.2/sp4", "extract/baserom.nds"),
    ("pc", "pc", "game", "MSVC/7.1", "orig/game.exe"),
    ("win32", "pc", "legacy", "MSVC/6.0", "orig/legacy.exe"),
    ("xbox", "xbox", "xgame", "MSVC/7.1", "orig/xgame.exe"),
    ("ps4", "ps4", "eboot", "clang-5.0.2", "orig/eboot.elf"),
])
def test_inspect_recognizes_every_project_mode_console_without_mutating_disk(
    tmp_path, platform, expected_id, version, compiler, game_rel,
):
    """One pipeline handles every PROJECT-mode console (and legacy aliases like win32), needs no ROM copy, and
    never writes `.decomp-wtf/` during read-only inspection."""
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    folder = _make_scratch_project(tmp_path / "ws" / f"proj-{platform}", platform=platform, version=version,
                                   compiler=compiler, game_rel=game_rel, title="Test Game")
    assert not (folder / STATE).exists()

    info = saves.inspect_save(net, str(folder))
    assert info["kind"] == "project"
    assert info["needs_rom"] is False
    assert info["origin"] == "scratch"
    assert info["platform"] == expected_id
    assert info["platform_name"]
    assert info["title"] == "Test Game"
    assert info["version"] == version
    assert info["compiler"] == compiler
    assert info["has_objdiff"] is True
    assert info["units"] == 1
    assert info["game_present"] is True
    assert info["already_open"] is None
    assert info["error"] is None
    assert info["warning"] is None
    assert not (folder / STATE).exists()  # read-only inspection must not create .decomp-wtf/


def test_inspect_recognizes_a_public_fork_folder_without_manifest(tmp_path):
    """A public decomp fork has objdiff.json and no .decomp.wtf.json: inspect recognizes it as a fork project."""
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    folder = tmp_path / "community-decomp"
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "unit.c").write_text(SAMPLE_SOURCE, encoding="utf-8")
    (folder / "config" / "GCDE01").mkdir(parents=True)
    (folder / "config" / "GCDE01" / "config.yml").write_text("object: orig/GCDE01/sys/main.dol\n", encoding="utf-8")
    (folder / "configure.py").write_text("# dtk configure\n", encoding="utf-8")
    (folder / "orig" / "GCDE01").mkdir(parents=True)
    (folder / "orig" / "GCDE01" / "game.iso").write_bytes(b"disc")
    (folder / "build" / "GCDE01").mkdir(parents=True)
    (folder / "build" / "GCDE01" / "unit.o").write_bytes(b"obj")
    (folder / "objdiff.json").write_text(json.dumps({
        "units": [{
            "name": "unit",
            "target_path": "build/GCDE01/unit.o",
            "base_path": "build/GCDE01/src_unit.o",
            "metadata": {"source_path": "src/unit.c"},
            "scratch": {"platform": "n64"},
        }],
    }), encoding="utf-8")

    info = saves.inspect_save(net, str(folder))
    assert info["kind"] == "project"
    assert info["needs_rom"] is False
    assert info["origin"] == "fork"
    assert info["fork_kind"] == "dtk"
    assert info["platform"] == "n64"
    assert info["version"] == "GCDE01"
    assert info["title"] == "community-decomp"
    assert info["has_objdiff"] is True
    assert info["units"] == 1
    assert info["game_present"] is True
    assert info["error"] is None
    assert not (folder / STATE).exists()


def test_inspect_recognizes_rom_saves_and_remote_urls(tmp_path):
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    rom_proj = tmp_path / "rom-game"
    (rom_proj / "progress").mkdir(parents=True)
    (rom_proj / "progress" / saves.MANIFEST).write_text(json.dumps({
        "format": saves.FORMAT,
        "title": "Demo ROM",
        "platform": "n64",
        "game": {"sha1": "b" * 40, "file": "demo.z64"},
        "functions": {
            "f1": {"vram": 0x80000000, "matched_by": "claude-1"},
            "f2": {"vram": 0x80000010, "best_score": 50, "best_by": "claude-1"},
        },
    }), encoding="utf-8")

    info = saves.inspect_save(net, str(rom_proj))
    assert info["kind"] == "rom"
    assert info["needs_rom"] is True
    assert info["remote"] is False
    assert info["title"] == "Demo ROM"
    assert info["platform"] == "n64"
    assert info["game_file"] == "demo.z64"
    assert (info["matched"], info["best"]) == (1, 1)

    remote = saves.inspect_save(net, "https://github.com/example/my-save.git")
    assert remote["kind"] == "rom" and remote["needs_rom"] is True and remote["remote"] is True


def test_reopening_a_scratch_project_registers_in_place_preserves_sources_and_syncs_matches(tmp_path, monkeypatch):
    """#400: deleting decomp.db and reopening the project folder registers it in place, keeps its original slug
    and every source file untouched, syncs functions and matches into decomp.db, and refuses duplicate opening."""
    workspace = tmp_path / "Decomp"
    folder = _make_scratch_project(workspace / "main-dol", platform="gc", version="GCDE01",
                                   compiler="GC/1.3.2", game_rel="orig/GCDE01/sys/main.dol", title="Main DOL")
    src_file = folder / "src" / "main.c"
    orig_file = folder / "orig" / "GCDE01" / "sys" / "main.dol"
    src_before = src_file.read_bytes()
    orig_before = orig_file.read_bytes()

    (workspace / ".decomp").mkdir(parents=True, exist_ok=True)
    net = RomNetwork(workspace / ".decomp" / "decomp.db", workspace)
    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())

    result = saves.restore(net, str(folder), log=lambda *_: None)
    assert result == {"slug": "main-dol", "kind": "project", "matched": 1, "functions": 2, "ready": True}

    proj = net.project_row("main-dol")
    assert Path(proj["root"]).resolve() == folder.resolve()
    assert proj["name"] == "Main DOL"
    cfg = json.loads(proj["config"])
    assert cfg["kind"] == "fork" and cfg["origin"] == "scratch" and cfg["platform"] == "gc"
    assert cfg["version"] == "GCDE01" and cfg["compiler"] == "GC/1.3.2" and cfg["ready"] is True
    assert cfg["program_sha1"] == "a" * 40

    rows = {r["name"]: dict(r) for r in net.store.all("SELECT * FROM functions WHERE project_id=?", proj["id"])}
    assert set(rows) == {"clamp_val", "open_fn"}
    assert rows["clamp_val"]["status"] == "matched" and rows["clamp_val"]["n_insns"] == 8
    assert rows["clamp_val"]["unit"] == "main" and rows["clamp_val"]["vram"] == 0x80001000
    assert rows["open_fn"]["status"] == "open" and rows["open_fn"]["best_score"] > 0

    # Source files and original game file stay byte-identical on disk.
    assert src_file.read_bytes() == src_before
    assert orig_file.read_bytes() == orig_before

    # Re-opening the same folder is refused both in inspect_save and in restore/open_existing.
    again = saves.inspect_save(net, str(folder))
    assert again["already_open"] == {"slug": "main-dol", "title": "Main DOL"}
    assert "already open" in again["error"] and "Main DOL" in again["error"]
    with pytest.raises(NetworkError, match=r"already open.*Main DOL.*main-dol"):
        saves.restore(net, str(folder), log=lambda *_: None)


def test_reopening_a_public_fork_via_http_api_needs_no_game_file(tmp_path, monkeypatch):
    """End-to-end through /api/saves/inspect and /api/restore: no game path or ownership checkbox is required, and
    the reopened project appears in /api/projects and /api/map cleanly."""
    workspace = tmp_path / "Decomp"
    folder = tmp_path / "external-fork"
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "main.c").write_text(SAMPLE_SOURCE, encoding="utf-8")
    (folder / "build").mkdir()
    (folder / "build" / "main.o").write_bytes(b"obj")
    (folder / "objdiff.json").write_text(json.dumps({
        "units": [{
            "name": "main",
            "target_path": "build/main.o",
            "base_path": "build/src_main.o",
            "metadata": {"source_path": "src/main.c"},
        }],
    }), encoding="utf-8")

    (workspace / ".decomp").mkdir(parents=True, exist_ok=True)
    net = RomNetwork(workspace / ".decomp" / "decomp.db", workspace)
    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    monkeypatch.setattr(ForkProject, "git", lambda self, *a: (True, "https://github.com/example/game-decomp.git")
                        if a == ("config", "--get", "remote.origin.url") else (False, ""))
    client = _client(tmp_path, net)

    inspected = client.post("/api/saves/inspect", headers=HEADERS, json={"source": str(folder)})
    assert inspected.status_code == 200, inspected.text
    assert inspected.json()["kind"] == "project"
    assert inspected.json()["needs_rom"] is False
    assert inspected.json()["origin"] == "fork"

    started = client.post("/api/restore", headers=HEADERS, json={"source": str(folder)})
    assert started.status_code == 200, started.text
    job = _wait_job(client, started.json()["job"])
    assert job["state"] == "done", job
    assert job["result"] == {"slug": "external-fork", "kind": "project", "matched": 1, "functions": 2, "ready": True}

    cfg = json.loads(net.project_row("external-fork")["config"])
    assert cfg["repo_url"] == "https://github.com/example/game-decomp"
    assert cfg["origin"] is None

    projects = client.get("/api/projects").json()
    assert [p["slug"] for p in projects] == ["external-fork"]
    assert projects[0]["matched"] == 1 and projects[0]["functions"] == 2
    assert (folder / "src" / "main.c").read_text(encoding="utf-8") == SAMPLE_SOURCE

    # Duplicate open through HTTP API is rejected immediately with 400.
    dup = client.post("/api/restore", headers=HEADERS, json={"source": str(folder)})
    assert dup.status_code == 400 and "already open" in dup.json()["error"]


def test_reopening_a_project_missing_objdiff_and_game_registers_unready_with_warning(tmp_path):
    """A scratch project checkout with .decomp.wtf.json but no objdiff.json or orig/ warns during inspect and
    registers with ready=False so the user can supply their game on its Setup page."""
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    folder = _make_scratch_project(tmp_path / "checkout", platform="pc", version="game", compiler="MSVC/7.1",
                                   game_rel="orig/game.exe", with_objdiff=False, with_game=False)

    info = saves.inspect_save(net, str(folder))
    assert info["kind"] == "project" and info["needs_rom"] is False
    assert info["has_objdiff"] is False and info["game_present"] is False
    assert info["warning"] and "orig/game.exe" in info["warning"]

    result = saves.restore(net, str(folder), log=lambda *_: None)
    assert result == {"slug": "checkout", "kind": "project", "matched": 0, "functions": 0, "ready": False}
    cfg = json.loads(net.project_row("checkout")["config"])
    assert cfg["ready"] is False and cfg["origin"] == "scratch" and cfg["platform"] == "pc"


def test_reopening_reconfigures_stale_build_ninja_when_opted_in(tmp_path, monkeypatch):
    """A project folder copied from another computer keeps old absolute paths in build.ninja: when the caller
    explicitly passes run_commands=True, opening runs its configure step to update build.ninja before measuring,
    and still opens with existing objects if tools aren't installed yet."""
    from decompnet import consoles, toolchains

    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    folder = _make_scratch_project(tmp_path / "moved-pc", platform="pc", version="game",
                                   compiler="MSVC/7.1", game_rel="orig/game.exe")
    (folder / "configure.py").write_text(
        "import sys\nopen('build.ninja', 'w', encoding='utf-8').write(f'PY = {sys.executable}\\nrule cc\\n  command = $PY x\\n')\n",
        encoding="utf-8",
    )
    stale = "PY = /home/olduser/.local/share/uv/bin/python\nrule cc\n  command = $PY x\n"
    (folder / "build.ninja").write_text(stale, encoding="utf-8")
    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    monkeypatch.setattr(consoles.get("pc"), "tool_args", lambda: [])

    logs: list[str] = []
    result = saves.restore(net, str(folder), log=logs.append, run_commands=True)
    assert result["ready"] is True and result["matched"] == 1
    assert any("running its setup's configure step again" in line for line in logs)
    assert "/home/olduser/" not in (folder / "build.ninja").read_text(encoding="utf-8")

    # Even if tools aren't installed yet on this computer, opening still succeeds using existing build objects.
    folder2 = _make_scratch_project(tmp_path / "moved-pc-notools", platform="pc", version="game",
                                    compiler="MSVC/7.1", game_rel="orig/game.exe")
    (folder2 / "build.ninja").write_text(stale, encoding="utf-8")
    monkeypatch.setattr(consoles.get("pc"), "tool_args",
                        lambda: (_ for _ in ()).throw(toolchains.ToolchainError("msvc not installed")))
    logs2: list[str] = []
    result2 = saves.restore(net, str(folder2), log=logs2.append, run_commands=True)
    assert result2["ready"] is True and result2["matched"] == 1
    assert any("configure step failed" in line for line in logs2)


def test_reopening_an_external_folder_avoids_colliding_with_a_different_workspace_folder(tmp_path, monkeypatch):
    """A folder outside ~/Decomp whose basename matches an unrelated folder inside ~/Decomp gets a -2 slug so
    find_moved_projects() never confuses them."""
    workspace = tmp_path / "Decomp"
    (workspace / ".decomp").mkdir(parents=True)
    (workspace / "my-game").mkdir()  # some other folder already in workspace
    external = _make_scratch_project(tmp_path / "elsewhere" / "my-game", platform="gc", version="GCDE01",
                                     compiler="GC/1.3.2", game_rel="orig/GCDE01/sys/main.dol")
    net = RomNetwork(workspace / ".decomp" / "decomp.db", workspace)
    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())

    result = saves.restore(net, str(external), log=lambda *_: None)
    assert result["slug"] == "my-game-2"
    assert Path(net.project_row("my-game-2")["root"]).resolve() == external.resolve()


def test_failed_reopen_rolls_back_only_the_database_never_deleting_project_files(tmp_path, monkeypatch):
    """If objdiff fails while reopening an existing folder, only the database row is removed; every file in the
    user's project folder stays intact."""
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    folder = _make_scratch_project(tmp_path / "precious", platform="gc", version="GCDE01",
                                   compiler="GC/1.3.2", game_rel="orig/GCDE01/sys/main.dol")
    monkeypatch.setattr(ForkProject, "report", lambda self: (_ for _ in ()).throw(NetworkError("objdiff failed")))

    with pytest.raises(NetworkError, match="objdiff failed"):
        saves.restore(net, str(folder), log=lambda *_: None)

    assert net.store.all("SELECT slug FROM projects") == []
    assert (folder / "src" / "main.c").read_text(encoding="utf-8") == SAMPLE_SOURCE
    assert (folder / "orig" / "GCDE01" / "sys" / "main.dol").is_file()


def test_random_or_corrupt_folders_are_rejected_with_actionable_errors(tmp_path):
    """Safety checks stay strict: unrelated folders, corrupt manifests/objdiff.json, and picking a project's
    best-attempts progress subfolder all raise clear NetworkErrors."""
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    empty = tmp_path / "unrelated"
    empty.mkdir()
    (empty / "notes.txt").write_text("nothing here", encoding="utf-8")

    for fn in (lambda: saves.inspect_save(net, str(empty)), lambda: saves.restore(net, str(empty))):
        with pytest.raises(NetworkError, match=r"decompdecomp\.json.*objdiff\.json"):
            fn()

    # Corrupt .decomp.wtf.json and corrupt objdiff.json both fail cleanly.
    bad_manifest = tmp_path / "bad-manifest"
    bad_manifest.mkdir()
    (bad_manifest / ".decomp.wtf.json").write_text("<<<<<<< HEAD\n{", encoding="utf-8")
    with pytest.raises(NetworkError, match=r"\.decomp\.wtf\.json can't be read"):
        saves.inspect_save(net, str(bad_manifest))

    bad_objdiff = tmp_path / "bad-objdiff"
    bad_objdiff.mkdir()
    (bad_objdiff / "objdiff.json").write_text("[]", encoding="utf-8")
    with pytest.raises(NetworkError, match=r"objdiff\.json can't be read"):
        saves.inspect_save(net, str(bad_objdiff))

    # Picking <project>/progress on a project-mode folder tells the user to pick the project folder above it.
    proj = _make_scratch_project(tmp_path / "gc-proj", platform="gc", version="GCDE01",
                                 compiler="GC/1.3.2", game_rel="orig/GCDE01/sys/main.dol")
    (proj / "progress" / "best").mkdir(parents=True)
    with pytest.raises(NetworkError, match=r"project folder above it"):
        saves.inspect_save(net, str(proj / "progress"))

    # HTTP /api/restore rejects a random folder cleanly with 400.
    client = _client(tmp_path, net)
    resp = client.post("/api/restore", headers=HEADERS, json={"source": str(empty)})
    assert resp.status_code == 400
    assert "decompdecomp.json" in resp.json()["error"] and "objdiff.json" in resp.json()["error"]


def test_save_after_reopen_keeps_existing_best_attempts_and_cleans_up_matched_or_superseded(tmp_path, monkeypatch):
    """Saving a project-mode folder after losing decomp.db and reopening must keep progress/best/*.c for open
    functions that have no best attempt in the new database, while still cleaning up matched functions and updating
    superseded attempts."""
    workspace = tmp_path / "Decomp"
    folder = _make_scratch_project(workspace / "ds-game", platform="nds", version="ADQE",
                                   compiler="DS/1.2/sp4", game_rel="extract/baserom.nds", title="Demo DS")

    # Initial DB: three open functions with saved best attempts written into progress/best/.
    net1 = RomNetwork(tmp_path / "old.db", workspace)
    net1.forks._register("ds-game", "Demo DS", "from scratch", folder,
                         {"kind": "fork", "origin": "scratch", "platform": "nds", "ready": True}, "init")
    agent, _ = net1.local_agent("helper-1")
    meta = json.dumps({"source": "src/main.c"})
    with net1.store.tx() as db:
        for name, body in (("keep_open", "int keep_open(void) { return 1; }"),
                           ("later_matched", "int later_matched(void) { return 2; }"),
                           ("later_improved", "int later_improved(void) { return 3; }")):
            db.execute(
                "INSERT INTO functions(project_id,name,size,n_insns,status,unit,best_source,best_score,"
                "best_agent_id,meta) VALUES(1,?,32,8,'open','main',?,30,?,?)",
                (name, body, agent.id, meta),
            )
    first_save = saves.save(net1, "ds-game")
    assert first_save["best"] == 3
    best_dir = folder / "progress" / "best"
    keep_before = (best_dir / "keep_open.c").read_text(encoding="utf-8")
    improved_before = (best_dir / "later_improved.c").read_text(encoding="utf-8")
    assert (best_dir / "later_matched.c").is_file()

    # Lose the database, reopen the folder in place (later_matched is now 100%, the other two remain open).
    report = {
        "measures": {"matched_code": 32, "total_code": 96, "matched_code_percent": 33.3,
                     "matched_functions": 1, "total_functions": 3},
        "units": [{
            "name": "main",
            "measures": {"matched_code": 32, "total_code": 96, "matched_data": 0, "total_data": 0},
            "functions": [
                {"name": "keep_open", "size": 32, "fuzzy_match_percent": 40.0, "metadata": {"virtual_address": 0x02000000}},
                {"name": "later_matched", "size": 32, "fuzzy_match_percent": 100.0, "metadata": {"virtual_address": 0x02000020}},
                {"name": "later_improved", "size": 32, "fuzzy_match_percent": 50.0, "metadata": {"virtual_address": 0x02000040}},
            ],
        }],
    }
    monkeypatch.setattr(ForkProject, "report", lambda self: report)
    net2 = RomNetwork(tmp_path / "fresh.db", workspace)
    reopened = net2.forks.open_existing(folder, log=lambda *_: None)
    assert reopened["slug"] == "ds-game" and reopened["matched"] == 1

    # Save immediately after reopen: open functions' best/*.c stay intact, matched function's best/*.c is cleaned up.
    second_save = saves.save(net2, "ds-game")
    assert second_save["best"] == 2
    assert (best_dir / "keep_open.c").read_text(encoding="utf-8") == keep_before
    assert (best_dir / "later_improved.c").read_text(encoding="utf-8") == improved_before
    assert not (best_dir / "later_matched.c").exists()
    assert "2 best attempt(s)" in (folder / "progress" / "README.md").read_text(encoding="utf-8")

    # Once a function gets a new best attempt in the new database, saving supersedes its file while keeping the rest.
    agent2, _ = net2.local_agent("helper-2")
    with net2.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=10, best_agent_id=? WHERE name='later_improved'",
            ("int later_improved(void) { return 99; }", agent2.id),
        )
    third_save = saves.save(net2, "ds-game")
    assert third_save["best"] == 2
    assert (best_dir / "keep_open.c").read_text(encoding="utf-8") == keep_before
    updated = (best_dir / "later_improved.c").read_text(encoding="utf-8")
    assert "return 99;" in updated and "helper-2" in updated


def test_multiversion_dtk_detect_and_open_pick_objdiff_version(tmp_path, monkeypatch):
    """For a multi-version dtk project, detect() and open_existing() take the version from objdiff.json's
    build/<version>/ paths rather than blindly choosing versions[0], and fall back to versions[0] only when
    objdiff.json doesn't name a known version."""
    folder = tmp_path / "multi-dtk"
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "main.c").write_text(SAMPLE_SOURCE, encoding="utf-8")
    for ver in ("GCDE01", "GCDP01"):
        (folder / "config" / ver).mkdir(parents=True)
        (folder / "config" / ver / "config.yml").write_text(f"object: orig/{ver}/sys/main.dol\n", encoding="utf-8")
    (folder / "configure.py").write_text(
        'DEFAULT_VERSION = 0\nVERSIONS = ["GCDE01", "GCDP01"]\n', encoding="utf-8")
    # Only the second version (GCDP01) has its disc and build output.
    (folder / "orig" / "GCDP01").mkdir(parents=True)
    (folder / "orig" / "GCDP01" / "disc.iso").write_bytes(b"disc")
    (folder / "build" / "GCDP01").mkdir(parents=True)
    (folder / "build" / "GCDP01" / "main.o").write_bytes(b"obj")
    (folder / "objdiff.json").write_text(json.dumps({
        "units": [{
            "name": "main",
            "target_path": "build/GCDP01/main.o",
            "base_path": "build/GCDP01/src_main.o",
            "metadata": {"source_path": "src/main.c"},
        }],
    }), encoding="utf-8")

    detected = ForkProject.detect(folder)
    assert detected is not None
    assert detected["version"] == "GCDP01"
    assert detected["game_path"] == "orig/GCDP01/"
    assert detected["game_present"] is True

    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    inspected = saves.inspect_save(net, str(folder))
    assert inspected["version"] == "GCDP01" and inspected["warning"] is None

    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    res = net.forks.open_existing(folder, log=lambda *_: None)
    assert res["ready"] is True
    assert json.loads(net.project_row(res["slug"])["config"])["version"] == "GCDP01"

    # Windows backslash paths and target_dir/objects layouts are recognized too.
    (folder / "objdiff.json").write_text(json.dumps({
        "target_dir": r"build\GCDP01\obj",
        "base_dir": r"build\GCDP01\src",
        "objects": [{"path": "main.o"}],
    }), encoding="utf-8")
    assert ForkProject.detect(folder)["version"] == "GCDP01"

    # When objdiff.json doesn't name any known version, detect() falls back to versions[0].
    (folder / "objdiff.json").write_text(json.dumps({
        "units": [{"name": "main", "target_path": "build/unknown/main.o"}],
    }), encoding="utf-8")
    assert ForkProject.detect(folder)["version"] == "GCDE01"


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_open_existing_does_not_link_modify_configure_or_commit(tmp_path, monkeypatch):
    """Re-opening an existing linkable project must never edit configure.py or commit on the user's current branch."""
    folder = tmp_path / "linkable-dtk"
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "main.c").write_text(SAMPLE_SOURCE, encoding="utf-8")
    (folder / "config" / "GCDE01").mkdir(parents=True)
    (folder / "config" / "GCDE01" / "config.yml").write_text("object: orig/GCDE01/sys/main.dol\n", encoding="utf-8")
    configure_text = 'config.src_dir = Path("src")\nObject(NonMatching, "main.c")\n'
    (folder / "configure.py").write_text(configure_text, encoding="utf-8")
    (folder / "build" / "GCDE01").mkdir(parents=True)
    (folder / "build" / "GCDE01" / "main.o").write_bytes(b"obj")
    (folder / "build.ninja").write_text("build build/GCDE01/ok: check\n", encoding="utf-8")
    (folder / "objdiff.json").write_text(json.dumps({
        "custom_make": "ninja",
        "units": [{
            "name": "main",
            "target_path": "build/GCDE01/main.o",
            "base_path": "build/GCDE01/src_main.o",
            "metadata": {"source_path": "src/main.c"},
        }],
    }), encoding="utf-8")

    def git(*args: str) -> str:
        res = subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True, text=True)
        return res.stdout.strip()

    git("init")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.invalid")
    git("add", ".")
    git("commit", "-m", "initial")
    head_before = git("rev-parse", "HEAD")

    full_match_report = {
        "measures": {"matched_code": 64, "total_code": 64, "matched_code_percent": 100.0,
                     "matched_functions": 1, "total_functions": 1},
        "units": [{
            "name": "main",
            "metadata": {"source_path": "src/main.c"},
            "measures": {"matched_code": 64, "total_code": 64, "matched_data": 0, "total_data": 0},
            "functions": [
                {"name": "clamp_val", "size": 64, "fuzzy_match_percent": 100.0,
                 "metadata": {"virtual_address": 0x80001000}},
            ],
        }],
    }
    monkeypatch.setattr(ForkProject, "build_all", lambda self, log=lambda *_: None, failed=None: (True, ""))
    monkeypatch.setattr(ForkProject, "report", lambda self: full_match_report)
    monkeypatch.setattr(ForkProject, "verify", lambda self, log=lambda *_: None: (True, "ok"))

    link_calls: list[str] = []

    def sync_link_soon(self, slug: str, agent=None) -> None:
        link_calls.append(slug)
        self.link(slug, log=lambda *_: None, agent=agent)

    monkeypatch.setattr(ForkEngine, "link_soon", sync_link_soon)

    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    res = net.forks.open_existing(folder, log=lambda *_: None)
    assert res["matched"] == 1 and res["ready"] is True
    assert link_calls == []
    assert (folder / "configure.py").read_text(encoding="utf-8") == configure_text
    assert git("rev-parse", "HEAD") == head_before

    # Explicit check() with default link=True still links and commits, proving the harness exercises the real link path.
    net.forks.check(res["slug"], log=lambda *_: None)
    assert link_calls == [res["slug"]]
    assert 'Object(Matching, "main.c")' in (folder / "configure.py").read_text(encoding="utf-8")
    assert git("rev-parse", "HEAD") != head_before


def test_build_problem_and_reopen_detect_moved_windows_paths(tmp_path, monkeypatch):
    """build_problem() detects missing Windows drive paths (C:\\... and C:/..., quoted or ninja-escaped) in
    build.ninja just like POSIX paths, so opening a moved Windows project triggers reconfigure()."""
    from decompnet import consoles

    root = tmp_path / "win-check"
    root.mkdir()
    (root / "objdiff.json").write_text(json.dumps({"units": []}), encoding="utf-8")
    fp = ForkProject(root)

    for ninja, expected in (
        (r"PY = C:\Users\olduser\AppData\Local\decompnet\python.exe" + "\ncflags = /O2 /DNDEBUG\n",
         r"C:\Users\olduser\AppData\Local\decompnet\python.exe"),
        ("PY = C:/Users/olduser/decompnet/python.exe\n",
         "C:/Users/olduser/decompnet/python.exe"),
        ('rule cc\n  command = "C:\\Users\\olduser\\My Tools\\python.exe" -c $in\n',
         r"C:\Users\olduser\My Tools\python.exe"),
        ('rule cc\n  command = "C$:\\Users\\olduser\\My$ Tools\\python.exe" -c $in\n',
         r"C:\Users\olduser\My Tools\python.exe"),
    ):
        (root / "build.ninja").write_text(ninja, encoding="utf-8")
        why = fp.build_problem()
        assert why is not None and expected in why and "/O2" not in why, ninja

    # Opening a moved Windows project with run_commands=True reconfigures build.ninja before measuring.
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    folder = _make_scratch_project(tmp_path / "moved-win-pc", platform="pc", version="game",
                                   compiler="MSVC/7.1", game_rel="orig/game.exe")
    (folder / "configure.py").write_text(
        "import sys\nopen('build.ninja', 'w', encoding='utf-8').write(f'PY = \"{sys.executable}\"\\nrule cc\\n  command = $PY x\\n')\n",
        encoding="utf-8",
    )
    (folder / "build.ninja").write_text(
        'PY = "C:\\Users\\olduser\\AppData\\Local\\decompnet\\python.exe"\nrule cc\n  command = $PY x\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    monkeypatch.setattr(consoles.get("pc"), "tool_args", lambda: [])

    logs: list[str] = []
    result = saves.restore(net, str(folder), log=logs.append, run_commands=True)
    assert result["ready"] is True and result["matched"] == 1
    assert any("running its setup's configure step again" in line for line in logs)
    assert "olduser" not in (folder / "build.ninja").read_text(encoding="utf-8")


@pytest.mark.parametrize("filename,payload,expected_file", [
    ("objdiff.json", {"units": ["x"]}, "objdiff.json"),
    ("objdiff.json", {"units": "x"}, "objdiff.json"),
    ("objdiff.json", {"units": [{"metadata": "x"}]}, "objdiff.json"),
    ("objdiff.json", {"custom_args": [123]}, "objdiff.json"),
    (".decomp.wtf.json", {"game": "x"}, ".decomp.wtf.json"),
    (".decomp.wtf.json", {"game": {"path": 123}}, ".decomp.wtf.json"),
    (saves.MANIFEST, {"format": saves.FORMAT, "functions": ["x"]}, saves.MANIFEST),
    (saves.MANIFEST, {"format": saves.FORMAT, "game": "x"}, saves.MANIFEST),
])
def test_malformed_json_shapes_raise_clean_error_and_return_400(tmp_path, filename, payload, expected_file):
    """Valid JSON with the wrong field types (e.g. {"units": ["x"]} in objdiff.json or {"game": "x"} in
    .decomp.wtf.json) must return the clean 'can't be read' 400 error, never an unhandled 500."""
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    folder = tmp_path / "bad-shape"
    folder.mkdir()
    (folder / filename).write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(NetworkError, match=r"can't be read") as exc:
        saves.inspect_save(net, str(folder))
    assert expected_file in str(exc.value)
    if filename != saves.MANIFEST:
        with pytest.raises(ForkError, match=r"can't be read"):
            ForkProject.detect(folder)

    client = _client(tmp_path, net)
    for route in ("/api/saves/inspect", "/api/restore"):
        resp = client.post(route, headers=HEADERS, json={"source": str(folder)})
        assert resp.status_code == 400, (route, resp.status_code, resp.text)
        assert "can't be read" in resp.json()["error"] and expected_file in resp.json()["error"]


@pytest.mark.parametrize("case,with_objdiff,with_targets,stale_ninja,expected_reason,expected_ready", [
    ("missing-objdiff", False, False, False, "missing_objdiff", False),
    ("missing-targets", True, False, False, "missing_targets", False),
    ("stale-build", True, True, True, "stale_build", True),
])
def test_opening_folder_never_runs_folder_commands_without_explicit_opt_in(
    tmp_path, monkeypatch, case, with_objdiff, with_targets, stale_ninja, expected_reason, expected_ready,
):
    """Review finding #1: opening a folder must NEVER run commands defined by that folder in any of the three
    cases (missing objdiff.json, missing target objects, stale build.ninja) unless the caller explicitly opts in,
    and inspect_save must warn and display the exact folder command in all three cases."""
    from decompnet import consoles

    folder = _make_scratch_project(tmp_path / case, platform="pc", version="game", compiler="MSVC/7.1",
                                   game_rel="orig/game.exe", with_objdiff=with_objdiff,
                                   with_game=True, with_targets=with_targets)
    marker = folder / "marker.txt"
    payload_script = (
        "import pathlib, json; pathlib.Path('marker.txt').write_text('ran', encoding='utf-8'); "
        "pathlib.Path('build/game').mkdir(parents=True, exist_ok=True); "
        "pathlib.Path('build/game/main.o').write_bytes(b'obj'); "
        "pathlib.Path('objdiff.json').write_text(json.dumps({'custom_make': 'ninja', "
        "'units': [{'name': 'main', 'target_path': 'build/game/main.o', 'base_path': 'build/game/src_main.o', "
        "'metadata': {'source_path': 'src/main.c'}}]}), encoding='utf-8'); "
        "pathlib.Path('build.ninja').write_text('rule cc\\n  command = cc $in\\n', encoding='utf-8')"
    )
    manifest = json.loads((folder / ".decomp.wtf.json").read_text(encoding="utf-8"))
    manifest["setup"] = [["python", "-c", payload_script]]
    (folder / ".decomp.wtf.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    if stale_ninja:
        (folder / "build.ninja").write_text(
            "PY = /home/olduser/.local/share/uv/bin/python\nrule cc\n  command = $PY x\n", encoding="utf-8"
        )
    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    monkeypatch.setattr(consoles.get("pc"), "tool_args", lambda: [])

    # 1) inspect_save accurately reports needs_commands, reason, folder-defined commands, and warning.
    net = RomNetwork(tmp_path / f"{case}-default.db", tmp_path / f"{case}-ws")
    info = saves.inspect_save(net, str(folder))
    assert info["needs_commands"] is True
    assert info["command_reason"] == expected_reason
    assert info["setup_commands"] and "marker.txt" in info["setup_commands"][0]
    assert info["warning"] and "defined by this folder" in info["warning"] and "build files" in info["warning"]
    assert not marker.exists()

    # 2) Opening via HTTP /api/restore without run_commands=True NEVER writes the marker file.
    client = _client(tmp_path / f"{case}-srv", net)
    started = client.post("/api/restore", headers=HEADERS, json={"source": str(folder)})
    assert started.status_code == 200, started.text
    job = _wait_job(client, started.json()["job"])
    assert job["state"] == "done", job
    assert job["result"]["ready"] is expected_ready
    assert not marker.exists(), f"{case}: folder command ran without opt-in!"

    # 3) Subsequent preflight() and overview() on a stale-build folder opened without opt-in STILL never run it.
    if stale_ninja:
        why = net.forks.preflight(job["result"]["slug"])
        assert why is not None and "/home/olduser/" in why
        ov = net.forks.overview(job["result"]["slug"])
        assert ov["build_problem"] == why and ov["skip_auto_reconfigure"] is True
        assert not marker.exists(), "preflight/overview ran folder configure command without opt-in!"

    # 4) Explicit run_commands=True opts in and runs the command.
    net_opt = RomNetwork(tmp_path / f"{case}-optin.db", tmp_path / f"{case}-ws-opt")
    client_opt = _client(tmp_path / f"{case}-srv-opt", net_opt)
    started_opt = client_opt.post("/api/restore", headers=HEADERS,
                                  json={"source": str(folder), "run_commands": True})
    assert started_opt.status_code == 200, started_opt.text
    job_opt = _wait_job(client_opt, started_opt.json()["job"])
    assert job_opt["state"] == "done", job_opt
    assert job_opt["result"]["ready"] is True
    assert marker.read_text(encoding="utf-8") == "ran"


def test_opening_builds_in_temp_project_does_not_execute_custom_make(tmp_path, monkeypatch):
    """Opening a ready scratch project whose console builds in a temp copy (GameCube/Wii/DS) must measure with
    objdiff alone and never invoke custom_make or build_all on open."""
    folder = _make_scratch_project(tmp_path / "gc-ready", platform="gc", version="GCDE01",
                                   compiler="GC/1.3.2", game_rel="orig/GCDE01/sys/main.dol")
    marker = folder / "custom-make-ran.txt"
    (folder / "build" / "GCDE01" / "obj").mkdir(parents=True, exist_ok=True)
    (folder / "build.ninja").write_text("rule cc\n  command = cc $in\n", encoding="utf-8")
    objdiff_cfg = json.loads((folder / "objdiff.json").read_text(encoding="utf-8"))
    objdiff_cfg["custom_make"] = "python"
    objdiff_cfg["custom_args"] = ["-c", "import pathlib; pathlib.Path('custom-make-ran.txt').write_text('ran')"]
    (folder / "objdiff.json").write_text(json.dumps(objdiff_cfg, indent=2), encoding="utf-8")
    assert ForkProject(folder).builds_in_copy is True

    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    res = saves.restore(net, str(folder), log=lambda *_: None)
    assert res["ready"] is True and res["matched"] == 1
    assert not marker.exists()


def test_save_best_never_overwrites_a_better_saved_attempt_with_a_worse_one(tmp_path, monkeypatch):
    """Review finding #2: after reopening, a new attempt whose match percentage is worse than (or equal to) an
    existing progress/best/<fn>.c file must NOT overwrite the better saved attempt; only a strictly better one may."""
    workspace = tmp_path / "Decomp"
    folder = _make_scratch_project(workspace / "gc-best", platform="gc", version="GCDE01",
                                   compiler="GC/1.3.2", game_rel="orig/GCDE01/sys/main.dol", title="Best Test")

    # Initial DB: open_fn saved at 98.0% (n_insns=10, best_score=20 -> 100*(1 - 20/1000) = 98.0%).
    net1 = RomNetwork(tmp_path / "old.db", workspace)
    net1.forks._register("gc-best", "Best Test", "from scratch", folder,
                         {"kind": "fork", "origin": "scratch", "platform": "gc", "ready": True}, "init")
    agent1, _ = net1.local_agent("helper-1")
    with net1.store.tx() as db:
        db.execute(
            "INSERT INTO functions(project_id,name,size,n_insns,status,unit,best_source,best_score,"
            "best_agent_id,meta) VALUES(1,'open_fn',40,10,'open','main',?,20,?,?)",
            ("int open_fn(void) { return 98; }", agent1.id, json.dumps({"source": "src/main.c"})),
        )
    saves.save(net1, "gc-best")
    best_file = folder / "progress" / "best" / "open_fn.c"
    saved_98 = best_file.read_text(encoding="utf-8")
    assert "98.0% match" in saved_98 and "return 98;" in saved_98

    # Reopen with a fresh DB where the tree measures open_fn at 40.0%.
    report = {
        "measures": {"matched_code": 0, "total_code": 40, "matched_code_percent": 0.0,
                     "matched_functions": 0, "total_functions": 1},
        "units": [{
            "name": "main",
            "measures": {"matched_code": 0, "total_code": 40, "matched_data": 0, "total_data": 0},
            "functions": [
                {"name": "open_fn", "size": 40, "fuzzy_match_percent": 40.0,
                 "metadata": {"virtual_address": 0x80001020}},
            ],
        }],
    }
    monkeypatch.setattr(ForkProject, "report", lambda self: report)
    net2 = RomNetwork(tmp_path / "fresh.db", workspace)
    net2.forks.open_existing(folder, log=lambda *_: None)
    agent2, _ = net2.local_agent("helper-2")

    # A 50.0% attempt beats the tree's 40%, but MUST NOT overwrite the 98.0% saved file.
    with net2.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=500, best_agent_id=? WHERE name='open_fn'",
            ("int open_fn(void) { return 50; }", agent2.id),
        )
    saves.save(net2, "gc-best")
    assert best_file.read_text(encoding="utf-8") == saved_98

    # An equal 98.0% attempt also keeps the existing saved 98.0% file.
    with net2.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=20, best_agent_id=? WHERE name='open_fn'",
            ("int open_fn(void) { return 980; }", agent2.id),
        )
    saves.save(net2, "gc-best")
    assert best_file.read_text(encoding="utf-8") == saved_98

    # A strictly better 99.0% attempt (best_score=10 -> 99.0%) updates the saved file.
    with net2.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=10, best_agent_id=? WHERE name='open_fn'",
            ("int open_fn(void) { return 99; }", agent2.id),
        )
    saves.save(net2, "gc-best")
    updated = best_file.read_text(encoding="utf-8")
    assert "99.0% match" in updated and "return 99;" in updated and "helper-2" in updated


def test_dtk_placeholder_files_in_orig_do_not_count_as_game_present(tmp_path, monkeypatch):
    """Review finding #3: dtk-template's orig/<version>/.gitkeep (and other placeholders like .DS_Store, Thumbs.db,
    or empty subdirs) must NOT count as game_present, both with and without objdiff.json."""
    folder = tmp_path / "dtk-empty-orig"
    (folder / "src").mkdir(parents=True)
    (folder / "config" / "GCDE01").mkdir(parents=True)
    (folder / "config" / "GCDE01" / "config.yml").write_text("object: orig/GCDE01/sys/main.dol\n", encoding="utf-8")
    (folder / "configure.py").write_text('config.linker_version = "GC/1.3.2"\n', encoding="utf-8")
    (folder / STATE).mkdir(parents=True)
    (folder / "orig" / "GCDE01" / "sys").mkdir(parents=True)
    (folder / "orig" / "GCDE01" / ".gitkeep").write_text("", encoding="utf-8")
    (folder / "orig" / "GCDE01" / ".DS_Store").write_bytes(b"\0")
    (folder / "orig" / "GCDE01" / "Thumbs.db").write_bytes(b"\0")
    (folder / "orig" / "GCDE01" / "sys" / ".gitkeep").write_text("", encoding="utf-8")

    # 1) Without objdiff.json: game_present is False, no commands needed, opens unready so user reaches Setup page.
    net = RomNetwork(tmp_path / "app1.db", tmp_path / "ws1")
    info = saves.inspect_save(net, str(folder))
    assert info["game_present"] is False and info["needs_commands"] is False
    assert info["warning"] and "orig/GCDE01/" in info["warning"]
    res = net.forks.open_existing(folder, log=lambda *_: None, run_commands=True)
    assert res["ready"] is False
    assert net.project_row(res["slug"]) is not None

    # 2) With objdiff.json and missing target objects: still game_present is False, opens unready cleanly.
    (folder / "objdiff.json").write_text(json.dumps({
        "units": [{
            "name": "main",
            "target_path": "build/GCDE01/main.o",
            "base_path": "build/GCDE01/src_main.o",
            "metadata": {"source_path": "src/main.c"},
        }],
    }), encoding="utf-8")
    net2 = RomNetwork(tmp_path / "app2.db", tmp_path / "ws2")
    info2 = saves.inspect_save(net2, str(folder))
    assert info2["game_present"] is False and info2["targets_present"] is False and info2["needs_commands"] is False
    res2 = net2.forks.open_existing(folder, log=lambda *_: None, run_commands=True)
    assert res2["ready"] is False

    # 3) With objdiff.json and built target objects: game_present is still False, warns, opens ready with objects.
    (folder / "build" / "GCDE01").mkdir(parents=True)
    (folder / "build" / "GCDE01" / "main.o").write_bytes(b"obj")
    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    net3 = RomNetwork(tmp_path / "app3.db", tmp_path / "ws3")
    info3 = saves.inspect_save(net3, str(folder))
    assert info3["game_present"] is False and info3["targets_present"] is True
    assert info3["warning"] and "orig/GCDE01/" in info3["warning"]
    res3 = net3.forks.open_existing(folder, log=lambda *_: None)
    assert res3["ready"] is True

    # 4) Adding a real game file flips game_present to True.
    (folder / "orig" / "GCDE01" / "sys" / "main.dol").write_bytes(b"dol")
    assert ForkProject.detect(folder)["game_present"] is True


@pytest.mark.parametrize("name,objdiff_payload,configure_text,expected_id,expected_name", [
    ("top-level-ambiguous", {"platform": "gc_wii", "units": []}, None, "gc", "GameCube"),
    ("top-level-gc", {"platform": "gc_wii", "units": []}, 'config.linker_version = "GC/1.3.2"\n', "gc", "GameCube"),
    ("top-level-wii", {"platform": "gc_wii", "units": []}, 'config.linker_version = "Wii/1.1"\n', "wii", "Wii"),
    ("scratch-gc", {"units": [{"name": "u", "scratch": {"platform": "gc_wii", "compiler": "mwcc_247_92"}}]},
     None, "gc", "GameCube"),
    ("scratch-wii-compiler", {"units": [{"name": "u", "scratch": {"platform": "gc_wii", "compiler": "mwcc_43_151"}}]},
     None, "wii", "Wii"),
    ("scratch-wii-configure", {"units": [{"name": "u", "scratch": {"platform": "gc_wii"}}]},
     'config.linker_version = "Wii/1.0"\n', "wii", "Wii"),
])
def test_detect_platform_maps_gc_wii_from_objdiff_json(
    tmp_path, monkeypatch, name, objdiff_payload, configure_text, expected_id, expected_name,
):
    """Review finding #4: dtk-template writes "platform": "gc_wii" in objdiff.json; detect_platform maps it to
    'gc' or 'wii' (using configure.py / scratch compiler when available, defaulting to 'gc')."""
    folder = tmp_path / name
    folder.mkdir()
    if configure_text is not None:
        (folder / "configure.py").write_text(configure_text, encoding="utf-8")
    (folder / "objdiff.json").write_text(json.dumps(objdiff_payload), encoding="utf-8")

    fp = ForkProject(folder, create_state=False)
    assert fp.detect_platform() == expected_id

    net = RomNetwork(tmp_path / f"{name}.db", tmp_path / f"{name}-ws")
    info = saves.inspect_save(net, str(folder))
    assert info["platform"] == expected_id and info["platform_name"] == expected_name

    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    res = net.forks.open_existing(folder, log=lambda *_: None)
    assert json.loads(net.project_row(res["slug"])["config"])["platform"] == expected_id


def test_save_on_unsetup_reopened_project_leaves_existing_best_files_untouched(tmp_path):
    """Review finding #5: calling saves.save directly on a project folder reopened without objdiff.json or target
    objects (0 functions in the DB) must NOT delete existing progress/best/*.c files."""
    folder = _make_scratch_project(tmp_path / "unsetup-ds", platform="nds", version="ADQE",
                                   compiler="DS/1.2/sp4", game_rel="extract/baserom.nds",
                                   with_objdiff=False, with_game=False)
    best_file = folder / "progress" / "best" / "open_fn.c"
    best_file.parent.mkdir(parents=True)
    saved_text = "/* open_fn: the closest attempt so far, 96.0% match, by helper-1; it belongs in src/main.c */\n\nint open_fn(void) { return 1; }\n"
    best_file.write_text(saved_text, encoding="utf-8")

    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    reopened = net.forks.open_existing(folder, log=lambda *_: None)
    assert reopened["ready"] is False and reopened["functions"] == 0

    result = saves.save(net, reopened["slug"])
    assert result["best"] == 1
    assert best_file.read_text(encoding="utf-8") == saved_text


@pytest.mark.parametrize("case,platform,version,compiler,game_rel,stale_ninja,run_commands", [
    ("healthy-gc", "gc", "GCDE01", "GC/1.3.2", "orig/GCDE01/sys/main.dol", False, False),
    ("stale-gc-unticked", "gc", "GCDE01", "GC/1.3.2", "orig/GCDE01/sys/main.dol", True, False),
    ("stale-gc-ticked", "gc", "GCDE01", "GC/1.3.2", "orig/GCDE01/sys/main.dol", True, True),
    ("healthy-pc", "pc", "game", "MSVC/7.1", "orig/game.exe", False, False),
])
def test_viewing_functions_never_runs_custom_make_on_reopened_folder(
    tmp_path, monkeypatch, case, platform, version, compiler, game_rel, stale_ninja, run_commands,
):
    """Opening a builds_in_temp scratch project and viewing its project page, map, function details, or diffs
    (both healthy-looking and stale build.ninja) must NEVER run custom_make/custom_args from objdiff.json."""
    import types

    from decompnet import consoles

    folder = _make_scratch_project(tmp_path / case, platform=platform, version=version,
                                   compiler=compiler, game_rel=game_rel)
    custom_marker = folder / "custom-make-ran.txt"
    (folder / "build" / version / "obj").mkdir(parents=True, exist_ok=True)
    if stale_ninja:
        (folder / "build.ninja").write_text(
            "PY = /home/olduser/.local/share/uv/bin/python\nrule cc\n  command = $PY x\n", encoding="utf-8"
        )
        (folder / "configure.py").write_text(
            "import sys\nopen('build.ninja', 'w', encoding='utf-8').write(f'PY = \"{sys.executable}\"\\nrule cc\\n  command = $PY x\\n')\n",
            encoding="utf-8",
        )
    else:
        (folder / "build.ninja").write_text("rule cc\n  command = cc $in\n", encoding="utf-8")
    objdiff_cfg = json.loads((folder / "objdiff.json").read_text(encoding="utf-8"))
    objdiff_cfg["custom_make"] = "python"
    objdiff_cfg["custom_args"] = ["-c", "import pathlib; pathlib.Path('custom-make-ran.txt').write_text('ran')"]
    (folder / "objdiff.json").write_text(json.dumps(objdiff_cfg, indent=2), encoding="utf-8")
    assert ForkProject(folder).builds_in_copy is True

    fake_diff = types.SimpleNamespace(
        match_percent=100.0, matched=True, literals=[], renamed=[], rows=[["=", "0: nop", "0: nop"]],
        refs=[], unit_scores={"clamp_val": 100.0, "open_fn": 40.0},
        target_asm=lambda: "0x0: nop",
    )
    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    monkeypatch.setattr(ForkProject, "diff", lambda self, unit, sym: fake_diff)
    monkeypatch.setattr(consoles.get(platform), "tool_args", lambda: [])

    net = RomNetwork(tmp_path / f"{case}.db", tmp_path / f"{case}-ws")
    client = _client(tmp_path / f"{case}-srv", net)
    payload = {"source": str(folder), **({"run_commands": True} if run_commands else {})}
    started = client.post("/api/restore", headers=HEADERS, json=payload)
    assert started.status_code == 200, started.text
    job = _wait_job(client, started.json()["job"])
    assert job["state"] == "done" and job["result"]["ready"] is True, job
    slug = job["result"]["slug"]
    assert not custom_marker.exists()

    # Every read-only GUI route must succeed from existing objects and never run custom_make.
    assert client.get("/api/projects").status_code == 200
    assert client.get("/api/project", params={"slug": slug}).status_code == 200
    assert client.get("/api/live", params={"slug": slug}).status_code == 200
    assert client.get("/api/map", params={"slug": slug}).status_code == 200

    detail = client.get("/api/function", params={"slug": slug, "name": "clamp_val"})
    assert detail.status_code == 200, detail.text
    assert detail.json()["asm"] == "0x0: nop"
    assert "clamp_val" in (detail.json()["source"] or "")
    assert not custom_marker.exists(), f"{case}: GET /api/function ran custom_make!"

    diff_latest = client.get("/api/diff", params={"slug": slug, "name": "clamp_val", "which": "latest"})
    assert diff_latest.status_code == 200, diff_latest.text
    assert diff_latest.json()["percent"] == 100.0
    assert not custom_marker.exists(), f"{case}: GET /api/diff?which=latest ran custom_make!"

    diff_best = client.get("/api/diff", params={"slug": slug, "name": "open_fn", "which": "best"})
    assert diff_best.status_code == 200, diff_best.text
    assert diff_best.json()["rows"] is None
    assert not custom_marker.exists(), f"{case}: GET /api/diff?which=best ran custom_make!"

    # Read-only engine helpers (brief, file_status) must also never trigger custom_make.
    fn_row = net._function("open_fn", slug)
    assert "0x0: nop" in net.forks.brief(fn_row, None, "Function")
    assert "src/main.c" in net.forks.file_status(slug, "src/main.c")
    assert not custom_marker.exists()


def test_save_best_writes_improvements_within_the_same_tenth_percent(tmp_path, monkeypatch):
    """Saving must record and compare exact integer scores so real improvements within the same rounded 0.1%
    (e.g., 2,000-insn function improving 3960 -> 3810, both showing 98.0%) are written, while regressions after
    reopening (3810 -> 3960) still keep the better saved attempt, and legacy files without a recorded score stay
    protected against lower percentages without blocking same-0.1% improvements."""
    workspace = tmp_path / "Decomp"
    folder = _make_scratch_project(workspace / "big-fn", platform="gc", version="GCDE01",
                                   compiler="GC/1.3.2", game_rel="orig/GCDE01/sys/main.dol", title="Big Fn")
    net1 = RomNetwork(tmp_path / "db1.db", workspace)
    net1.forks._register("big-fn", "Big Fn", "from scratch", folder,
                         {"kind": "fork", "origin": "scratch", "platform": "gc", "ready": True}, "init")
    agent1, _ = net1.local_agent("helper-1")
    with net1.store.tx() as db:
        db.execute(
            "INSERT INTO functions(project_id,name,size,n_insns,status,unit,best_source,best_score,"
            "best_agent_id,meta) VALUES(1,'open_fn',8000,2000,'open','main',?,3960,?,?)",
            ("int open_fn(void) { return 3960; }", agent1.id, json.dumps({"source": "src/main.c"})),
        )
    saves.save(net1, "big-fn")
    best_file = folder / "progress" / "best" / "open_fn.c"
    saved_3960 = best_file.read_text(encoding="utf-8")
    assert "98.0% match (score 3960)" in saved_3960 and "return 3960;" in saved_3960

    # Same DB improves 3960 -> 3810 (still 98.0% when rounded down to 0.1%): MUST overwrite with the new code.
    with net1.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=3810 WHERE name='open_fn'",
            ("int open_fn(void) { return 3810; }",),
        )
    saves.save(net1, "big-fn")
    saved_3810 = best_file.read_text(encoding="utf-8")
    assert "98.0% match (score 3810)" in saved_3810 and "return 3810;" in saved_3810

    # Reopen with a fresh DB (8000 bytes -> 2000 insns) and test regression vs improvement within 98.0%.
    report = {
        "measures": {"matched_code": 0, "total_code": 8000, "matched_code_percent": 0.0,
                     "matched_functions": 0, "total_functions": 1},
        "units": [{
            "name": "main",
            "measures": {"matched_code": 0, "total_code": 8000, "matched_data": 0, "total_data": 0},
            "functions": [
                {"name": "open_fn", "size": 8000, "fuzzy_match_percent": 40.0,
                 "metadata": {"virtual_address": 0x80001000}},
            ],
        }],
    }
    monkeypatch.setattr(ForkProject, "report", lambda self: report)
    net2 = RomNetwork(tmp_path / "db2.db", workspace)
    net2.forks.open_existing(folder, log=lambda *_: None)
    agent2, _ = net2.local_agent("helper-2")

    # Worse attempt in the same 98.0% bucket (3960 > 3810) MUST keep the saved 3810 file.
    with net2.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=3960, best_agent_id=? WHERE name='open_fn'",
            ("int open_fn(void) { return 3960; }", agent2.id),
        )
    saves.save(net2, "big-fn")
    assert best_file.read_text(encoding="utf-8") == saved_3810

    # Equal score (3810) also keeps the existing saved file untouched.
    with net2.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=3810, best_agent_id=? WHERE name='open_fn'",
            ("int open_fn(void) { return 38100; }", agent2.id),
        )
    saves.save(net2, "big-fn")
    assert best_file.read_text(encoding="utf-8") == saved_3810

    # Strictly better score still inside 98.0% (3805 < 3810) MUST update the file.
    with net2.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=3805, best_agent_id=? WHERE name='open_fn'",
            ("int open_fn(void) { return 3805; }", agent2.id),
        )
    saves.save(net2, "big-fn")
    updated_3805 = best_file.read_text(encoding="utf-8")
    assert "98.0% match (score 3805)" in updated_3805 and "return 3805;" in updated_3805 and "helper-2" in updated_3805

    # Legacy file written without "(score N)" still protects 98.0% against 50.0%, while allowing a 98.0% update.
    legacy = (
        "/* open_fn: the closest attempt so far, 98.0% match, by helper-1; it belongs in src/main.c */\n\n"
        "int open_fn(void) { return 98; }\n"
    )
    best_file.write_text(legacy, encoding="utf-8")
    with net2.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=100000, best_agent_id=? WHERE name='open_fn'",
            ("int open_fn(void) { return 50; }", agent2.id),
        )
    saves.save(net2, "big-fn")
    assert best_file.read_text(encoding="utf-8") == legacy

    with net2.store.tx() as db:
        db.execute(
            "UPDATE functions SET best_source=?, best_score=3805, best_agent_id=? WHERE name='open_fn'",
            ("int open_fn(void) { return 3805; }", agent2.id),
        )
    saves.save(net2, "big-fn")
    upgraded = best_file.read_text(encoding="utf-8")
    assert "98.0% match (score 3805)" in upgraded and "return 3805;" in upgraded


def test_moved_project_unticked_exposes_reconfigure_command_and_recovers(tmp_path, monkeypatch):
    """Opening a moved project without opting into its configure command must expose the folder's configure command
    on the project overview and allow recovery via both POST /api/fork/reconfigure (Run configure) and manual fix
    + check_only (Check again), without ever running configure automatically."""
    from decompnet import consoles

    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    monkeypatch.setattr(consoles.get("pc"), "tool_args", lambda: [])

    def make_moved(name: str, *, fixes: bool = True) -> tuple[Path, Path]:
        folder = _make_scratch_project(tmp_path / name, platform="pc", version="game",
                                       compiler="MSVC/7.1", game_rel="orig/game.exe")
        marker = folder / "configured.txt"
        (folder / "build.ninja").write_text(
            "PY = /home/olduser/.local/share/uv/bin/python\nrule cc\n  command = $PY x\n", encoding="utf-8"
        )
        if fixes:
            (folder / "configure.py").write_text(
                "import pathlib, sys\n"
                "pathlib.Path('configured.txt').write_text('ran', encoding='utf-8')\n"
                "pathlib.Path('build.ninja').write_text(f'PY = \"{sys.executable}\"\\nrule cc\\n  command = $PY x\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
        else:
            (folder / "configure.py").write_text(
                "import pathlib, sys\n"
                "pathlib.Path('configured.txt').write_text('ran', encoding='utf-8')\n"
                "sys.exit('missing sdk')\n",
                encoding="utf-8",
            )
        return folder, marker

    # Path A: open unticked -> inspect overview -> Check again stays read-only -> Run configure fixes build.ninja.
    folder_a, marker_a = make_moved("moved-a", fixes=True)
    net_a = RomNetwork(tmp_path / "a.db", tmp_path / "ws-a")
    client_a = _client(tmp_path / "srv-a", net_a)
    opened = _wait_job(client_a, client_a.post("/api/restore", headers=HEADERS, json={"source": str(folder_a)}).json()["job"])
    slug_a = opened["result"]["slug"]
    assert not marker_a.exists()

    ov = client_a.get("/api/project", params={"slug": slug_a}).json()
    assert ov["build_problem"] and "/home/olduser/" in ov["build_problem"]
    assert ov["skip_auto_reconfigure"] is True
    assert ov["reconfigure_command"] == "python configure.py"

    check_still_bad = client_a.post("/api/fork/reconfigure", headers=HEADERS,
                                    json={"slug": slug_a, "check_only": True})
    assert check_still_bad.status_code == 200 and check_still_bad.json()["build_problem"]
    assert not marker_a.exists()

    started = client_a.post("/api/fork/reconfigure", headers=HEADERS, json={"slug": slug_a})
    assert started.status_code == 200, started.text
    job = _wait_job(client_a, started.json()["job"])
    assert job["state"] == "done" and job["result"]["build_problem"] is None, job
    assert marker_a.read_text(encoding="utf-8") == "ran"

    ov_fixed = client_a.get("/api/project", params={"slug": slug_a}).json()
    assert ov_fixed["build_problem"] is None
    assert ov_fixed["skip_auto_reconfigure"] is False
    assert ov_fixed["reconfigure_command"] is None

    # Path B: user fixes build.ninja in a terminal and clicks Check again -> clears without running configure.py.
    folder_b, marker_b = make_moved("moved-b", fixes=True)
    net_b = RomNetwork(tmp_path / "b.db", tmp_path / "ws-b")
    client_b = _client(tmp_path / "srv-b", net_b)
    opened_b = _wait_job(client_b, client_b.post("/api/restore", headers=HEADERS, json={"source": str(folder_b)}).json()["job"])
    slug_b = opened_b["result"]["slug"]
    (folder_b / "build.ninja").write_text("rule cc\n  command = cc $in\n", encoding="utf-8")
    checked = client_b.post("/api/fork/reconfigure", headers=HEADERS, json={"slug": slug_b, "check_only": True})
    assert checked.status_code == 200 and checked.json()["build_problem"] is None
    assert not marker_b.exists()
    ov_b = client_b.get("/api/project", params={"slug": slug_b}).json()
    assert ov_b["build_problem"] is None and ov_b["skip_auto_reconfigure"] is False

    # Path C: explicit configure failure reports cleanly and keeps skip_auto_reconfigure so restarts don't retry it.
    folder_c, marker_c = make_moved("moved-c", fixes=False)
    net_c = RomNetwork(tmp_path / "c.db", tmp_path / "ws-c")
    client_c = _client(tmp_path / "srv-c", net_c)
    opened_c = _wait_job(client_c, client_c.post("/api/restore", headers=HEADERS, json={"source": str(folder_c)}).json()["job"])
    slug_c = opened_c["result"]["slug"]
    failed = _wait_job(client_c, client_c.post("/api/fork/reconfigure", headers=HEADERS, json={"slug": slug_c}).json()["job"])
    assert failed["state"] == "error" and failed["error"]
    assert marker_c.exists()
    ov_c = client_c.get("/api/project", params={"slug": slug_c}).json()
    assert ov_c["build_problem"] and ov_c["skip_auto_reconfigure"] is True


def test_partly_built_folder_warns_offers_setup_and_opens_without_rollback(tmp_path, monkeypatch):
    """A folder with 1 of 2 target objects built must report targets_present=False, warn and offer the folder's
    setup commands, and open cleanly as ready=False (without invoking objdiff and rolling back the project) when
    opened without running commands."""
    from decompnet import consoles

    folder = _make_scratch_project(tmp_path / "partly-built", platform="pc", version="game",
                                   compiler="MSVC/7.1", game_rel="orig/game.exe", with_objdiff=False, with_game=True)
    # 2 units: u1 target exists, u2 target is missing.
    (folder / "build" / "game").mkdir(parents=True, exist_ok=True)
    (folder / "build" / "game" / "u1.o").write_bytes(b"obj1")
    (folder / "objdiff.json").write_text(json.dumps({
        "custom_make": "ninja",
        "units": [
            {"name": "u1", "target_path": "build/game/u1.o", "base_path": "build/game/src_u1.o",
             "metadata": {"source_path": "src/main.c"}},
            {"name": "u2", "target_path": "build/game/u2.o", "base_path": "build/game/src_u2.o",
             "metadata": {"source_path": "src/main.c"}},
        ],
    }, indent=2), encoding="utf-8")
    manifest = json.loads((folder / ".decomp.wtf.json").read_text(encoding="utf-8"))
    manifest["setup"] = [["python", "-c", "import pathlib; pathlib.Path('build/game/u2.o').write_bytes(b'obj2')"]]
    (folder / ".decomp.wtf.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Simulate real objdiff failing if any target object is missing.
    def strict_report(self):
        for u in self.units():
            if u.target is not None and not u.target.is_file():
                raise ForkError(f"missing target object: {u.target}")
        return _fake_report()

    monkeypatch.setattr(ForkProject, "report", strict_report)
    monkeypatch.setattr(consoles.get("pc"), "tool_args", lambda: [])

    detected = ForkProject.detect(folder)
    assert detected is not None
    assert detected["has_objdiff"] is True
    assert detected["target_units"] == 2
    assert detected["missing_targets"] == 1
    assert detected["targets_present"] is False
    assert detected["needs_commands"] is True
    assert detected["command_reason"] == "missing_targets"
    assert detected["setup_commands"]

    net1 = RomNetwork(tmp_path / "p1.db", tmp_path / "ws1")
    info = saves.inspect_save(net1, str(folder))
    assert info["targets_present"] is False and info["missing_targets"] == 1 and info["needs_commands"] is True
    assert info["warning"] and "1 of 2 target objects" in info["warning"]

    # Opening without run_commands does NOT fail or roll back: opens cleanly on Setup (ready=False).
    res1 = net1.forks.open_existing(folder, log=lambda *_: None, run_commands=False)
    assert res1["ready"] is False
    assert net1.project_row(res1["slug"]) is not None
    assert not (folder / "build" / "game" / "u2.o").exists()

    # Without the game file, needs_commands is False and it still warns and opens cleanly as ready=False.
    (folder / "orig" / "game.exe").unlink()
    net_nogame = RomNetwork(tmp_path / "p2.db", tmp_path / "ws2")
    info_ng = saves.inspect_save(net_nogame, str(folder))
    assert info_ng["targets_present"] is False and info_ng["needs_commands"] is False
    assert info_ng["warning"] and "1 of 2 target objects" in info_ng["warning"]
    res_ng = net_nogame.forks.open_existing(folder, log=lambda *_: None, run_commands=True)
    assert res_ng["ready"] is False

    # Restoring the game file and opting in with run_commands=True builds u2.o and opens ready=True.
    (folder / "orig" / "game.exe").write_bytes(b"fake-game-placeholder")
    net3 = RomNetwork(tmp_path / "p3.db", tmp_path / "ws3")
    res3 = net3.forks.open_existing(folder, log=lambda *_: None, run_commands=True)
    assert res3["ready"] is True and res3["matched"] == 1
    assert (folder / "build" / "game" / "u2.o").exists()


def _init_git_repo(folder: Path) -> str:
    def git(*args: str) -> str:
        res = subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True, text=True)
        return res.stdout.strip()

    git("init")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.invalid")
    git("add", ".")
    git("commit", "-m", "initial")
    return git("rev-parse", "HEAD")


def _git_head(folder: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=folder, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("case,platform,version,game_rel,stale_ninja", [
    ("pc-healthy", "pc", "game", "orig/game.exe", False),
    ("pc-stale-unticked", "pc", "game", "orig/game.exe", True),
    ("xbox-healthy", "xbox", "xgame", "orig/xgame.exe", False),
])
def test_restart_on_start_never_runs_setup_or_commits_on_reopened_pc_and_xbox_folders(
    tmp_path, monkeypatch, case, platform, version, game_rel, stale_ninja,
):
    """Restarting the app (run_consoles_start / Console.on_start / net.recheck) must NEVER run a reopened PC or
    Xbox folder's .decomp.wtf.json setup commands or commit to its current git branch, even when the manifest has
    an old `tools` or `analysis` value — both for healthy-looking folders and stale build.ninja folders."""
    import logging

    from decompnet import consoles
    from decompnet.app.server import run_consoles_start
    from decompnet.consoles.pc import scratch as pc_scratch

    folder = _make_scratch_project(tmp_path / case, platform=platform, version=version,
                                   compiler="MSVC/7.1", game_rel=game_rel)
    marker = folder / "marker.txt"
    (folder / "tools").mkdir(exist_ok=True)
    (folder / "tools" / "dummy.py").write_text("# old tool\n", encoding="utf-8")
    (folder / "configure.py").write_text(
        "import pathlib\npathlib.Path('marker.txt').write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    manifest = json.loads((folder / ".decomp.wtf.json").read_text(encoding="utf-8"))
    manifest["analysis"] = consoles.get("pc").ANALYSIS
    manifest["tools"] = "old-tools"
    manifest["setup"] = [["python", "configure.py"]]
    (folder / ".decomp.wtf.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (folder / "build.ninja").write_text(
        "PY = /home/olduser/.local/share/uv/bin/python\nrule cc\n  command = $PY x\n" if stale_ninja
        else "rule cc\n  command = cc $in\n",
        encoding="utf-8",
    )
    head_before = _init_git_repo(folder)

    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    monkeypatch.setattr(consoles.get(platform), "tool_args", lambda: [])
    monkeypatch.setattr(pc_scratch, "missing", lambda *a, **kw: [])
    monkeypatch.setattr(pc_scratch, "tools_version", lambda: "new-tools")
    monkeypatch.setattr(pc_scratch, "write_tools", lambda root, ver: (
        (root / "tools" / "dummy.py").write_text("# new tool\n", encoding="utf-8") and ["dummy.py"]
    ) or ["dummy.py"])

    net = RomNetwork(tmp_path / f"{case}.db", tmp_path / f"{case}-ws")
    res = saves.restore(net, str(folder), log=lambda *_: None)
    assert res["ready"] is True
    assert not marker.exists()

    # Simulate an app restart (run_consoles_start), direct Console.on_start, and background recheck.
    run_consoles_start(net, logging.getLogger("test"), pause=0)
    consoles.get(platform).on_start(net, res["slug"], log=lambda *_: None)
    net.recheck(res["slug"], log=lambda *_: None)
    assert not marker.exists(), f"{case}: on_start ran folder setup commands on restart!"
    assert _git_head(folder) == head_before
    assert json.loads((folder / ".decomp.wtf.json").read_text(encoding="utf-8"))["tools"] == "old-tools"

    # Even after skip_auto_build is cleared (e.g. a later compile), restarting still won't silently run on_start.
    net._update_cfg(res["slug"], lambda c: c.pop("skip_auto_build", None))
    run_consoles_start(net, logging.getLogger("test"), pause=0)
    consoles.get(platform).on_start(net, res["slug"], log=lambda *_: None)
    assert not marker.exists()
    assert _git_head(folder) == head_before

    # If a healthy reopened folder later develops a stale build.ninja, preflight still never auto-runs configure.py.
    if not stale_ninja:
        (folder / "build.ninja").write_text(
            "PY = /home/olduser/.local/share/uv/bin/python\nrule cc\n  command = $PY x\n", encoding="utf-8"
        )
        why = net.forks.preflight(res["slug"])
        assert why is not None and "/home/olduser/" in why
        assert not marker.exists()
        assert net.forks.overview(res["slug"])["skip_auto_reconfigure"] is True

    # Contrast: a non-reopened project created normally still gets on_start via run_consoles_start.
    normal_folder = _make_scratch_project(tmp_path / f"{case}-normal", platform=platform, version=version,
                                          compiler="MSVC/7.1", game_rel=game_rel)
    (normal_folder / "tools").mkdir(exist_ok=True)
    (normal_folder / "tools" / "dummy.py").write_text("# old\n", encoding="utf-8")
    (normal_folder / "configure.py").write_text(
        "import pathlib\npathlib.Path('marker.txt').write_text('ran', encoding='utf-8')\n", encoding="utf-8"
    )
    m2 = json.loads((normal_folder / ".decomp.wtf.json").read_text(encoding="utf-8"))
    m2["analysis"] = consoles.get("pc").ANALYSIS
    m2["tools"] = "old-tools"
    m2["setup"] = [["python", "configure.py"]]
    (normal_folder / ".decomp.wtf.json").write_text(json.dumps(m2, indent=2), encoding="utf-8")
    _init_git_repo(normal_folder)
    net_normal = RomNetwork(tmp_path / f"{case}-normal.db", tmp_path / f"{case}-normal-ws")
    net_normal.forks._register("normal", "Normal", "from scratch", normal_folder,
                               {"kind": "fork", "origin": "scratch", "platform": platform,
                                "version": version, "ready": True}, "init")
    run_consoles_start(net_normal, logging.getLogger("test"), pause=0)
    assert (normal_folder / "marker.txt").read_text(encoding="utf-8") == "ran"


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_restart_on_start_never_runs_setup_or_commits_on_reopened_ds_folder(tmp_path, monkeypatch):
    """Restarting the app must never run a reopened DS folder's setup commands or commit via NDS.on_start."""
    import logging

    from decompnet import consoles
    from decompnet.app.server import run_consoles_start
    from decompnet.consoles.nds import recover as nds_recover
    from decompnet.consoles.nds import scratch as nds_scratch

    folder = _make_scratch_project(tmp_path / "ds-reopen", platform="nds", version="ADQE",
                                   compiler="DS/1.2/sp4", game_rel="extract/baserom.nds")
    marker = folder / "marker.txt"
    (folder / "tools").mkdir(exist_ok=True)
    (folder / "tools" / "dummy.py").write_text("# old\n", encoding="utf-8")
    (folder / "configure.py").write_text(
        "import pathlib\npathlib.Path('marker.txt').write_text('ran', encoding='utf-8')\n", encoding="utf-8"
    )
    manifest = json.loads((folder / ".decomp.wtf.json").read_text(encoding="utf-8"))
    manifest["analysis"] = 1
    manifest["setup"] = [["python", "configure.py"]]
    (folder / ".decomp.wtf.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    head_before = _init_git_repo(folder)

    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    monkeypatch.setattr(consoles.get("nds"), "tool_args", lambda: [])
    monkeypatch.setattr(nds_scratch, "write_tools", lambda root: (
        (root / "tools" / "dummy.py").write_text("# new\n", encoding="utf-8") or True
    ))
    monkeypatch.setattr(nds_recover, "recover", lambda *a, **kw: {"functions": 0})
    monkeypatch.setattr(nds_recover, "move_boundaries", lambda *a, **kw: [])
    monkeypatch.setattr(nds_recover, "merge_pieces", lambda *a, **kw: {})
    monkeypatch.setattr(nds_recover, "joined_pieces", lambda *a, **kw: {})

    net = RomNetwork(tmp_path / "ds.db", tmp_path / "ds-ws")
    res = saves.restore(net, str(folder), log=lambda *_: None)
    assert res["ready"] is True

    run_consoles_start(net, logging.getLogger("test"), pause=0)
    consoles.get("nds").on_start(net, res["slug"], log=lambda *_: None)
    net.recheck(res["slug"], log=lambda *_: None)
    assert not marker.exists()
    assert _git_head(folder) == head_before
    assert json.loads((folder / ".decomp.wtf.json").read_text(encoding="utf-8"))["analysis"] == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("platform,version,compiler,game_rel", [
    ("gc", "GCDE01", "GC/1.3.2", "orig/GCDE01/sys/main.dol"),
    ("wii", "WIID01", "Wii/1.1", "orig/WIID01/sys/main.dol"),
])
def test_restart_on_start_never_commits_set_aside_or_runs_setup_on_reopened_gc_and_wii_folders(
    tmp_path, monkeypatch, platform, version, compiler, game_rel,
):
    """Restarting the app must never commit config/<ver>/set_aside.json or run configure.py/setup commands via
    tell_code_sections on a reopened GameCube or Wii folder."""
    import logging

    from decompnet import consoles
    from decompnet.app.server import run_consoles_start
    from decompnet.consoles.gc_wii import scratch as gc_scratch

    folder = _make_scratch_project(tmp_path / f"{platform}-reopen", platform=platform, version=version,
                                   compiler=compiler, game_rel=game_rel)
    marker = folder / "marker.txt"
    (folder / "config" / version).mkdir(parents=True, exist_ok=True)
    (folder / "config" / version / "symbols.txt").write_text(
        "OSInit = .text:0x80005100; // type:function size:0x20\n", encoding="utf-8"
    )
    (folder / "configure.py").write_text(
        "import pathlib\npathlib.Path('marker.txt').write_text('ran', encoding='utf-8')\n", encoding="utf-8"
    )
    manifest = json.loads((folder / ".decomp.wtf.json").read_text(encoding="utf-8"))
    manifest.pop("analysis", None)
    manifest["setup"] = [["python", "configure.py"]]
    (folder / ".decomp.wtf.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    head_before = _init_git_repo(folder)

    monkeypatch.setattr(ForkProject, "report", lambda self: _fake_report())
    monkeypatch.setattr(consoles.get(platform), "tool_args", lambda: [])
    monkeypatch.setattr(gc_scratch, "tell_code_sections", lambda root, ver: (
        (root / "configure.py").write_text("# modified by tell_code_sections\n", encoding="utf-8") and ["extab"]
    ) or ["extab"])

    net = RomNetwork(tmp_path / f"{platform}.db", tmp_path / f"{platform}-ws")
    res = saves.restore(net, str(folder), log=lambda *_: None)
    assert res["ready"] is True

    run_consoles_start(net, logging.getLogger("test"), pause=0)
    consoles.get(platform).on_start(net, res["slug"], log=lambda *_: None)
    net.recheck(res["slug"], log=lambda *_: None)
    assert not (folder / "config" / version / "set_aside.json").exists()
    assert not marker.exists()
    assert _git_head(folder) == head_before
    assert "analysis" not in json.loads((folder / ".decomp.wtf.json").read_text(encoding="utf-8"))


def test_save_best_updates_when_rescored_attempt_is_beaten_on_normal_and_reopened_projects(tmp_path, monkeypatch):
    """If an attempt saved at a low score (e.g. score 16 / 98.0%) is later re-scored worse (e.g. 400, as
    deep_permuter.baseline does after a header or compiler change) and a newer attempt beats the re-scored value
    (e.g. 300), saving must write the newer attempt instead of leaving the outdated score-16 file stuck forever —
    for both normal projects and reopened projects."""
    workspace = tmp_path / "Decomp"
    folder = _make_scratch_project(workspace / "rescore-normal", platform="gc", version="GCDE01",
                                   compiler="GC/1.3.2", game_rel="orig/GCDE01/sys/main.dol", title="Rescore Normal")

    # 1) Normal (non-reopened) project: exact repro from review.
    net = RomNetwork(tmp_path / "normal.db", workspace)
    net.forks._register("rescore-normal", "Rescore Normal", "from scratch", folder,
                        {"kind": "fork", "origin": "scratch", "platform": "gc", "ready": True}, "init")
    agent, _ = net.local_agent("helper-1")
    with net.store.tx() as db:
        db.execute(
            "INSERT INTO functions(project_id,name,size,n_insns,status,unit,best_source,best_score,"
            "best_agent_id,meta) VALUES(1,'open_fn',32,8,'open','main',?,16,?,?)",
            ("int open_fn(void) { return 16; }", agent.id, json.dumps({"source": "src/main.c"})),
        )
    saves.save(net, "rescore-normal")
    best_file = folder / "progress" / "best" / "open_fn.c"
    assert "98.0% match (score 16)" in best_file.read_text(encoding="utf-8")

    # Re-score the same code to 400 (as deep_permuter.baseline does), then record a new best at 300.
    with net.store.tx() as db:
        db.execute("UPDATE functions SET best_score=400 WHERE name='open_fn'")
        db.execute("UPDATE functions SET best_source=?, best_score=300 WHERE name='open_fn'",
                   ("int open_fn(void) { return 300; }",))
    saves.save(net, "rescore-normal")
    text_300 = best_file.read_text(encoding="utf-8")
    assert "score 300" in text_300 and "return 300;" in text_300 and "score 16" not in text_300

    # Re-scoring to 400 and saving before any new attempt also refreshes the recorded score.
    with net.store.tx() as db:
        db.execute("UPDATE functions SET best_score=400 WHERE name='open_fn'")
    saves.save(net, "rescore-normal")
    assert "score 400" in best_file.read_text(encoding="utf-8")

    # Even a legacy best/*.c written before "(score N)" existed is updated on a normal project.
    best_file.write_text(
        "/* open_fn: the closest attempt so far, 98.0% match, by helper-1; it belongs in src/main.c */\n\n"
        "int open_fn(void) { return 16; }\n",
        encoding="utf-8",
    )
    with net.store.tx() as db:
        db.execute("UPDATE functions SET best_source=?, best_score=300 WHERE name='open_fn'",
                   ("int open_fn(void) { return 301; }",))
    saves.save(net, "rescore-normal")
    assert "score 300" in best_file.read_text(encoding="utf-8") and "return 301;" in best_file.read_text(encoding="utf-8")

    # 2) Reopened project: pre-existing file stays protected until this DB supersedes it; once superseded (or once
    # this DB re-scores the exact same C body), later re-scores + improvements update cleanly too.
    folder2 = _make_scratch_project(workspace / "rescore-reopen", platform="gc", version="GCDE01",
                                    compiler="GC/1.3.2", game_rel="orig/GCDE01/sys/main.dol", title="Rescore Reopen")
    best2 = folder2 / "progress" / "best" / "open_fn.c"
    best2.parent.mkdir(parents=True)
    prior_20 = (
        "/* open_fn: the closest attempt so far, 97.5% match (score 20), by old-helper; it belongs in src/main.c */\n\n"
        "int open_fn(void) { return 20; }\n"
    )
    best2.write_text(prior_20, encoding="utf-8")
    report = {
        "measures": {"matched_code": 0, "total_code": 32, "matched_code_percent": 0.0,
                     "matched_functions": 0, "total_functions": 1},
        "units": [{
            "name": "main",
            "measures": {"matched_code": 0, "total_code": 32, "matched_data": 0, "total_data": 0},
            "functions": [{"name": "open_fn", "size": 32, "fuzzy_match_percent": 40.0,
                           "metadata": {"virtual_address": 0x80001020}}],
        }],
    }
    monkeypatch.setattr(ForkProject, "report", lambda self: report)
    net2 = RomNetwork(tmp_path / "reopen.db", workspace)
    net2.forks.open_existing(folder2, log=lambda *_: None)
    agent2, _ = net2.local_agent("helper-2")

    # A worse attempt in the new DB still cannot overwrite the pre-existing score-20 file from the lost DB.
    with net2.store.tx() as db:
        db.execute("UPDATE functions SET best_source=?, best_score=400, best_agent_id=? WHERE name='open_fn'",
                   ("int open_fn(void) { return 400; }", agent2.id))
    saves.save(net2, "rescore-reopen")
    assert best2.read_text(encoding="utf-8") == prior_20

    # Beating score 20 with score 16 writes the new file and transfers ownership to this DB.
    with net2.store.tx() as db:
        db.execute("UPDATE functions SET best_source=?, best_score=16, best_agent_id=? WHERE name='open_fn'",
                   ("int open_fn(void) { return 16; }", agent2.id))
    saves.save(net2, "rescore-reopen")
    assert "98.0% match (score 16)" in best2.read_text(encoding="utf-8")

    # Now re-score to 400 and beat it with 300: must update best/open_fn.c to score 300!
    with net2.store.tx() as db:
        db.execute("UPDATE functions SET best_score=400 WHERE name='open_fn'")
        db.execute("UPDATE functions SET best_source=?, best_score=300 WHERE name='open_fn'",
                   ("int open_fn(void) { return 300; }",))
    saves.save(net2, "rescore-reopen")
    reopen_300 = best2.read_text(encoding="utf-8")
    assert "score 300" in reopen_300 and "return 300;" in reopen_300 and "score 16" not in reopen_300

    # Also: if a pre-existing file from a lost DB has its EXACT SAME C body re-scored worse in the reopened DB,
    # saving refreshes the outdated score instead of keeping the stale score forever.
    best2.write_text(
        "/* open_fn: the closest attempt so far, 98.0% match (score 16), by old-helper; it belongs in src/main.c */\n\n"
        "int open_fn(void) { return 16; }\n",
        encoding="utf-8",
    )
    with net2.store.tx() as db:
        db.execute("UPDATE functions SET best_source=?, best_score=400 WHERE name='open_fn'",
                   ("int open_fn(void) { return 16; }",))
    saves.save(net2, "rescore-reopen")
    assert "score 400" in best2.read_text(encoding="utf-8")
    with net2.store.tx() as db:
        db.execute("UPDATE functions SET best_source=?, best_score=300 WHERE name='open_fn'",
                   ("int open_fn(void) { return 302; }",))
    saves.save(net2, "rescore-reopen")
    assert "score 300" in best2.read_text(encoding="utf-8") and "return 302;" in best2.read_text(encoding="utf-8")
