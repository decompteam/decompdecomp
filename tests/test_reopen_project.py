"""Issue #400: resume an existing project-mode folder (GameCube, Wii, DS, PC, Xbox, PS4, or a public decomp fork)
when decomp.db is missing or on another machine, via Open a saved project, without copying or overwriting files."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from decompnet.app import saves
from decompnet.app.engine import RomNetwork
from decompnet.app.server import build
from decompnet.forks.project import STATE, ForkProject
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


def test_reopening_reconfigures_stale_build_ninja_before_checking(tmp_path, monkeypatch):
    """A project folder copied from another computer keeps old absolute paths in build.ninja: opening runs its
    configure step to update build.ninja before measuring, and still opens with existing objects if tools aren't
    installed yet."""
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
    result = saves.restore(net, str(folder), log=logs.append)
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
    result2 = saves.restore(net, str(folder2), log=logs2.append)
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
