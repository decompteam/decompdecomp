"""Sidebar visibility for projects undergoing initial import, fork clone, save restore, or room join."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from decompnet import consoles, limits
from decompnet.app import collab, forkengine, saves, window
from decompnet.app.engine import RomNetwork
from decompnet.app.server import build
from decompnet.app.support import Jobs
from decompnet.forks import ghidra
from decompnet.rom import split

from .test_loading import tiny_game

PORT, SECRET = 6498, "import-sidebar-secret"
WINDOW = {"User-Agent": f"Mozilla/5.0 AppleWebKit/605.1.15 {window.TOKEN_AGENT}{SECRET}"}
WRITE = {"X-Decomp": "1"}
DEMO = Path(collab.__file__).parent / "static" / "demo" / "demo-quest-64.z64"


@pytest.fixture
def server(tmp_path):
    home = tmp_path / "home"
    (home / ".decomp").mkdir(parents=True)
    net = RomNetwork(home / ".decomp" / "decomp.db", home)
    mcp, manager, security, _ = build(net, home / ".decomp", PORT, SECRET)
    app = mcp.streamable_http_app(transport_security=security, host="127.0.0.1")
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", headers=WINDOW)
    yield client, net, home
    manager.shutdown()


def wait_job(client: TestClient, jid: str) -> dict:
    for _ in range(200):
        data = client.get("/api/job", params={"id": jid}).json()
        if data["state"] != "running":
            return data
        time.sleep(0.01)
    raise AssertionError(f"job {jid} did not finish")


def test_running_import_shows_in_projects_and_state_and_updates_signature(server, monkeypatch):
    """A running import is exposed in /api/projects?since= and /api/state with live step updates that invalidate the
    5-second poll signature, while /api/projects without `since` stays a bare list for backward compatibility."""
    client, net, _ = server
    logged_first = threading.Event()
    allow_second = threading.Event()
    logged_second = threading.Event()
    allow_finish = threading.Event()

    def fake_import(game, **kwargs):
        log = kwargs["log"]
        log("reading header")
        logged_first.set()
        assert allow_second.wait(5)
        log("  splitting   functions\twith   extra\nwhitespace  ")
        logged_second.set()
        assert allow_finish.wait(5)
        tiny_game(net, "sample-game")
        return "sample-game"

    monkeypatch.setattr(net, "import_rom", fake_import)
    monkeypatch.setattr(net, "start_autopilot", lambda slug: None)

    try:
        res = client.post("/api/import?confirmed=1&name=sample.z64&title=Sample+Game&platform_short=N64",
                          content=b"fake-rom-bytes", headers=WRITE)
        assert res.status_code == 200, res.text
        jid = res.json()["job"]
        assert logged_first.wait(5)

        # /api/projects without `since` stays a plain JSON array.
        bare = client.get("/api/projects").json()
        assert isinstance(bare, list) and bare == []

        # /api/state exposes running imports immediately on initial load.
        st = client.get("/api/state").json()
        assert len(st["importing"]) == 1
        entry = st["importing"][0]
        assert entry["id"] == jid
        assert entry["kind"] == "import"
        assert entry["title"] == "Sample Game"
        assert entry["platform_short"] == "N64"
        assert entry["state"] == "running"
        assert entry["step"] == "reading header"
        assert entry["error"] is None
        assert isinstance(entry["started"], (int, float))

        # /api/projects?since= includes `importing` and honors `same` until something changes.
        first = client.get("/api/projects?since=").json()
        assert first["projects"] == []
        assert first["importing"] == [entry]
        assert client.get(f"/api/projects?since={first['sig']}").json() == {"sig": first["sig"], "same": True}

        # A new log line updates `step` (whitespace-collapsed) and changes `sig`.
        allow_second.set()
        assert logged_second.wait(5)
        second = client.get(f"/api/projects?since={first['sig']}").json()
        assert "same" not in second
        assert second["sig"] != first["sig"]
        assert second["importing"][0]["step"] == "splitting functions with extra whitespace"
        assert len(second["importing"][0]["step"]) <= 120
    finally:
        allow_second.set()
        allow_finish.set()

    done = wait_job(client, jid)
    assert done["state"] == "done" and done["result"] == {"slug": "sample-game"}

    # Once done, the job drops out of `importing` and the created project appears in `projects`.
    after = client.get(f"/api/projects?since={second['sig']}").json()
    assert after["importing"] == []
    assert [p["slug"] for p in after["projects"]] == ["sample-game"]
    assert client.get("/api/state").json()["importing"] == []


def test_all_project_creating_job_kinds_report_metadata_newest_first(server, tmp_path, monkeypatch):
    """Demo imports, upload/path fallbacks, fork clones, save restores and room joins all appear in `importing`
    newest-first with clean titles and platform labels, while unrelated background jobs stay out."""
    client, net, _ = server
    release = threading.Event()
    started = [threading.Event() for _ in range(5)]
    idx = {"n": 0}

    def hold(log, slug: str):
        i = idx["n"]
        idx["n"] += 1
        started[i].set()
        assert release.wait(5)
        return slug

    monkeypatch.setattr(net, "import_rom", lambda game, **kw: hold(kw["log"], "imp-slug"))
    monkeypatch.setattr(net, "start_autopilot", lambda slug: None)
    monkeypatch.setattr(net.forks, "clone", lambda repo, **kw: hold(kw["log"], "fork-slug"))
    monkeypatch.setattr(saves, "restore", lambda net_, source, game, log=None: {"slug": hold(log, "restore-slug")})
    monkeypatch.setattr(collab, "join_room", lambda net_, link, name, game, log=None: hold(log, "join-slug"))

    game_file = tmp_path / "own-copy.z64"
    game_file.write_bytes(b"game-bytes")

    try:
        j_demo = client.post("/api/import?demo=1", content=b"", headers=WRITE).json()["job"]
        assert started[0].wait(5)
        time.sleep(0.01)

        j_upload = client.post("/api/import?confirmed=1&name=archive-game.iso",
                               content=b"iso", headers=WRITE).json()["job"]
        assert started[1].wait(5)
        time.sleep(0.01)

        j_fork = client.post("/api/fork", json={"repo": "https://github.com/owner/sample-decomp.git",
                                                "platform": "gc"}, headers=WRITE).json()["job"]
        assert started[2].wait(5)
        time.sleep(0.01)

        j_restore = client.post("/api/restore", json={"source": "/saves/my-rpg/progress",
                                                      "path": str(game_file), "confirmed": True},
                                headers=WRITE).json()["job"]
        assert started[3].wait(5)
        time.sleep(0.01)

        j_join = client.post(
            f"/api/collab/join?link=https://room.test/join/CODE1&name=alex&confirmed=1&path={game_file}",
            content=b"", headers=WRITE,
        ).json()["job"]
        assert started[4].wait(5)

        importing = client.get("/api/projects?since=").json()["importing"]
        assert [item["id"] for item in importing] == [j_join, j_restore, j_fork, j_upload, j_demo]
        by_id = {item["id"]: item for item in importing}
        assert (by_id[j_demo]["kind"], by_id[j_demo]["title"], by_id[j_demo]["platform_short"]) == ("import", "Demo Quest 64", "N64")
        assert (by_id[j_upload]["kind"], by_id[j_upload]["title"], by_id[j_upload]["platform_short"]) == ("import", "archive-game", "")
        assert (by_id[j_fork]["kind"], by_id[j_fork]["title"], by_id[j_fork]["platform_short"]) == ("fork", "sample-decomp", "GameCube")
        assert (by_id[j_restore]["kind"], by_id[j_restore]["title"]) == ("restore", "my-rpg")
        assert (by_id[j_join]["kind"], by_id[j_join]["title"]) == ("join", "Team room")
        assert all(item["step"] == "starting" for item in importing)
    finally:
        release.set()

    for jid in (j_demo, j_upload, j_fork, j_restore, j_join):
        wait_job(client, jid)
    assert client.get("/api/projects?since=").json()["importing"] == []


def test_cancelled_import_leaves_importing_list(server, monkeypatch):
    """Cancelling a running import removes it from `importing` once the worker stops."""
    client, net, _ = server
    entered = threading.Event()
    proceed = threading.Event()

    def slow_import(game, **kw):
        entered.set()
        proceed.wait(5)
        kw["log"].check_cancel()
        return "never"

    monkeypatch.setattr(net, "import_rom", slow_import)

    try:
        jid = client.post("/api/import?confirmed=1&name=slow.bin&title=Slow+Game",
                          content=b"data", headers=WRITE).json()["job"]
        assert entered.wait(5)
        assert [i["id"] for i in client.get("/api/projects?since=").json()["importing"]] == [jid]
        # Dismissing a running job is refused.
        assert client.post("/api/job/dismiss", json={"id": jid}, headers=WRITE).json() == {"dismissed": False}
        assert client.post("/api/job/cancel", json={"id": jid}, headers=WRITE).json() == {"cancelled": True}
    finally:
        proceed.set()

    done = wait_job(client, jid)
    assert done["state"] == "cancelled"
    assert client.get("/api/projects?since=").json()["importing"] == []
    assert client.get("/api/state").json()["importing"] == []


def test_failed_import_stays_in_importing_until_dismissed(server, monkeypatch):
    """A failed import stays visible in `importing` with its error until POST /api/job/dismiss clears it."""
    client, net, _ = server

    def broken_import(game, **kw):
        kw["log"]("inspecting header")
        raise ValueError("corrupt game header")

    monkeypatch.setattr(net, "import_rom", broken_import)

    jid = client.post("/api/import?confirmed=1&name=bad.z64&title=Broken+Game&platform_short=N64",
                      content=b"bad", headers=WRITE).json()["job"]
    failed = wait_job(client, jid)
    assert failed["state"] == "error" and failed["error"] == "corrupt game header"

    before = client.get("/api/projects?since=").json()
    assert len(before["importing"]) == 1
    item = before["importing"][0]
    assert item["id"] == jid
    assert item["state"] == "error"
    assert item["error"] == "corrupt game header"
    assert item["step"] == "corrupt game header"
    assert client.get("/api/state").json()["importing"] == [item]

    # Write guard applies to /api/job/dismiss too.
    assert client.post("/api/job/dismiss", json={"id": jid}).status_code == 403
    assert client.post("/api/job/dismiss", json={"id": "missing"}, headers=WRITE).json() == {"dismissed": False}
    assert client.post("/api/job/dismiss", json={"id": jid}, headers=WRITE).json() == {"dismissed": True}

    after = client.get(f"/api/projects?since={before['sig']}").json()
    assert "same" not in after
    assert after["sig"] != before["sig"]
    assert after["importing"] == []
    assert client.get("/api/state").json()["importing"] == []


def test_a_retry_clears_the_failed_tries_before_it(server, monkeypatch):
    """A fork or join is tried again from its own dialog: each failed try left a row of its own in the sidebar."""
    client, net, _ = server
    answers = iter([ValueError("no such repository"), ValueError("no such repository"), "forked"])

    def clone(repo, **kw):
        if isinstance(answer := next(answers), Exception):
            raise answer
        return answer

    monkeypatch.setattr(net.forks, "clone", clone)

    def fork(name):
        jid = client.post("/api/fork", json={"repo": "https://github.com/a/b", "name": name}, headers=WRITE).json()["job"]
        wait_job(client, jid)
        return [i["id"] for i in client.get("/api/projects?since=").json()["importing"]], jid

    fork("One")
    shown, second = fork("One")
    assert shown == [second]
    assert fork("One")[0] == []


def cancelled_in(client, monkeypatch, owner, name, start):
    """Start a job, cancel it once it's in `owner.name`, let that go on, and wait for the job's end."""
    real, entered, go = getattr(owner, name), threading.Event(), threading.Event()

    def held(*args, **kw):
        entered.set()
        assert go.wait(10)
        return real(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(owner, name, held)
        jid = start().json()["job"]
        assert entered.wait(60)
        during = client.get("/api/projects?since=").json()
        assert client.post("/api/job/cancel", json={"id": jid}, headers=WRITE).json() == {"cancelled": True}
        go.set()
        assert wait_job(client, jid)["state"] == "cancelled"
    return during


def slugs(client) -> list[str]:
    return sorted(p["slug"] for p in client.get("/api/projects").json())


def upstream_repo(path):
    path.mkdir()
    (path / "a.c").write_text("int a;\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "a"]):
        subprocess.run(["git", *args], cwd=path, check=True)
    return path


def refuse_read_only(monkeypatch):
    """Deleting a read-only file fails, as it does on Windows."""
    real = os.unlink

    def unlink(path, *, dir_fd=None):
        if not os.stat(path, dir_fd=dir_fd, follow_symlinks=False).st_mode & stat.S_IWUSR:
            raise PermissionError(13, "Access is denied", str(path))
        real(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", unlink)


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
@pytest.mark.parametrize("windows", [False, True])
def test_a_cancelled_fork_leaves_no_project(server, tmp_path, monkeypatch, windows):
    """Cancelled during its clone, a fork was registered all the same. Its folder goes, git's read-only files with it;
    one that was there stays, and so does the repository it was cloned from."""
    client, net, home = server
    if windows and os.name != "nt":
        refuse_read_only(monkeypatch)
    repo = upstream_repo(tmp_path / "game")
    (home / "game").mkdir()
    (home / "game" / "mine.txt").write_text("mine")

    def start():
        return client.post("/api/fork", json={"repo": str(repo)}, headers=WRITE)

    # before it's registered, and (its own check done) at the very end
    cancelled_in(client, monkeypatch, forkengine, "run_cancellable", start)
    cancelled_in(client, monkeypatch, net.forks, "_register", start)
    assert slugs(client) == [] and sorted(p.name for p in home.iterdir() if p.name[0] != ".") == ["game"]
    assert (home / "game" / "mine.txt").read_text() == "mine" and (repo / "a.c").exists()


@pytest.mark.skipif(not DEMO.exists(), reason="needs the demo game")
def test_a_cancelled_import_removes_only_what_it_made(server, tmp_path, monkeypatch):
    """Cancelled while it's split, or while its compilers install (its project is there by then): neither the project
    nor its folder stays. The user's own copy, a folder with the same name, and a project imported before all do."""
    client, net, home = server
    own = tmp_path / "own-copy.z64"
    own.write_bytes(DEMO.read_bytes())
    (home / "demo-quest-64").mkdir()
    (home / "demo-quest-64" / "mine.txt").write_text("mine")
    monkeypatch.setattr(net, "install_compilers", lambda *a, **kw: {})
    monkeypatch.setattr(net, "start_autopilot", lambda slug: None)

    def start():
        return client.post(f"/api/import?confirmed=1&all_compilers=1&path={own}", content=b"", headers=WRITE)

    def folders():
        return sorted(p.name for p in home.iterdir() if p.name[0] != ".")

    cancelled_in(client, monkeypatch, split, "_splat", start)
    assert slugs(client) == [] and folders() == ["demo-quest-64"]
    during = cancelled_in(client, monkeypatch, net, "install_compilers", start)
    assert during["importing"][0]["slug"] == "demo-quest-64-2" == during["projects"][0]["slug"]
    assert slugs(client) == [] and folders() == ["demo-quest-64"]
    assert own.read_bytes() == DEMO.read_bytes()

    done = wait_job(client, start().json()["job"])
    assert done["state"] == "done", done["error"]
    cancelled_in(client, monkeypatch, net, "install_compilers", start)  # "already imported as ..."
    assert slugs(client) == ["demo-quest-64-2"] and folders() == ["demo-quest-64", "demo-quest-64-2"]
    assert (home / "demo-quest-64" / "mine.txt").read_text() == "mine"
    assert own.read_bytes() == DEMO.read_bytes()


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_a_fork_of_a_windows_folder_is_named_after_the_folder(server, tmp_path):
    """The name was what follows the last "/": of C:\\games\\game, all of it."""
    _, net, _ = server
    folder = tmp_path / "games\\game"  # (a name with a backslash elsewhere: the same text)
    folder.parent.mkdir(exist_ok=True)
    assert net.forks.clone(str(upstream_repo(folder)), log=lambda *_: None) == "game"


@pytest.mark.skipif(not DEMO.exists(), reason="needs the demo game")
def test_a_cancelled_restore_leaves_no_project_and_keeps_the_save(server, tmp_path, monkeypatch):
    """Cancelled in the import's last step, or once all was back, a restore left its project: it removed it only in
    between. The next try was then refused, as the game was "already open"."""
    client, net, home = server
    own, saved = tmp_path / "own-copy.z64", tmp_path / "saved"
    own.write_bytes(DEMO.read_bytes())
    first = net.import_rom(own, confirmed=True, log=lambda *_: None)
    saves.save(net, first, saved)
    root = net.project_row(first)["root"]
    net.remove_project(first)
    shutil.rmtree(root)
    kept = sorted(p.name for p in saved.rglob("*"))

    def start():
        return client.post("/api/restore", json={"confirmed": True, "source": str(saved), "path": str(own)}, headers=WRITE)

    cancelled_in(client, monkeypatch, type(consoles.get("n64")), "after_import", start)
    assert slugs(client) == [] and [p.name for p in home.iterdir() if p.name[0] != "."] == []
    real, done, go = saves.restore, threading.Event(), threading.Event()

    def held(*args, **kw):
        result = real(*args, **kw)
        done.set()
        assert go.wait(10)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(saves, "restore", held)
        jid = start().json()["job"]
        assert done.wait(60)
        client.post("/api/job/cancel", json={"id": jid}, headers=WRITE)
        go.set()
        assert wait_job(client, jid)["state"] == "cancelled"
    assert slugs(client) == [] and [p.name for p in home.iterdir() if p.name[0] != "."] == []
    assert sorted(p.name for p in saved.rglob("*")) == kept
    assert wait_job(client, start().json()["job"])["state"] == "done"


def test_an_import_that_fails_after_its_project_was_made_keeps_it(server, monkeypatch):
    """Only a cancel removes the project: one whose compilers couldn't be installed can still be worked on."""
    client, net, _ = server

    def broken_after(game, **kw):
        tiny_game(net, "made")
        kw["log"].created("made")
        raise ValueError("no compiler")

    monkeypatch.setattr(net, "import_rom", broken_after)
    jid = client.post("/api/import?confirmed=1&name=a.z64", content=b"rom", headers=WRITE).json()["job"]
    assert wait_job(client, jid)["state"] == "error"
    assert slugs(client) == ["made"]


def test_a_cancelled_join_leaves_the_room(server, tmp_path, monkeypatch):
    """Cancelled once it's linked, a join left a project whose room never ran, and a member on the host."""
    client, net, _ = server
    left = []

    held, go = threading.Event(), threading.Event()

    def join(*args, log=None):
        slug = "room-game"
        (tmp_path / slug).mkdir()
        tiny_game(net, slug)
        with net.store.tx() as db:
            db.execute("UPDATE projects SET root=? WHERE slug=?", (str(tmp_path / slug), slug))
        net.links[slug] = SimpleNamespace(stop=lambda: None, _req=lambda *a: left.append(a[1]))
        log.created(slug)
        held.set()
        assert go.wait(10)
        return slug

    monkeypatch.setattr(collab, "join_room", join)
    game = tmp_path / "own.z64"
    game.write_bytes(b"game")
    jid = client.post(f"/api/collab/join?link=https://room.test/join/A&name=a&confirmed=1&path={game}", content=b"",
                      headers=WRITE).json()["job"]
    assert held.wait(10)
    client.post("/api/job/cancel", json={"id": jid}, headers=WRITE)
    go.set()
    assert wait_job(client, jid)["state"] == "cancelled"
    assert left == ["/collab/leave"] and not net.links and slugs(client) == []
    assert not (tmp_path / "room-game").exists() and game.exists()


@pytest.mark.skipif(os.name == "nt", reason="a shell-script stand-in for Ghidra")
def test_cancelling_an_import_stops_ghidra(tmp_path, monkeypatch):
    """Cancel waited for Ghidra to end by itself, for up to an hour. The program it started (Java) stops too."""
    child = tmp_path / "child"
    fake = tmp_path / "analyzeHeadless"
    fake.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {child}.new\nmv {child}.new {child}\nwait\n")
    fake.chmod(0o755)
    monkeypatch.setattr(ghidra, "_headless", lambda: fake)
    monkeypatch.setattr(ghidra, "_env", lambda: None)
    monkeypatch.setattr(ghidra, "available", lambda: True)
    program = tmp_path / "game.exe"
    program.write_bytes(b"MZ" + bytes(64))
    jobs = Jobs()
    jid = jobs.start("import", lambda log: ghidra.functions(program))
    deadline = time.monotonic() + 20
    while not child.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    pid = int(child.read_text())
    assert jobs.cancel(jid)
    while jobs.jobs[jid]["state"] == "running" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert jobs.jobs[jid]["state"] == "cancelled"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_tool_isnt_started_for_a_cancelled_job(monkeypatch):
    def cancelled():
        raise RuntimeError("Cancelled.")

    monkeypatch.setattr(limits, "popen_in_job", lambda *a, **kw: pytest.fail("it was started"))
    with pytest.raises(RuntimeError, match="Cancelled"):
        limits.run_cancellable(["git"], cancelled)


@pytest.mark.skipif(os.name == "nt", reason="a shell script")
def test_a_stopped_tool_has_ended_when_its_folder_is_removed(monkeypatch):
    """Windows can't delete a file that a tool still ending has open: the caller removes its folder right after."""
    started = []
    real = limits.popen_in_job
    monkeypatch.setattr(limits, "popen_in_job", lambda *a, **kw: started.append(real(*a, **kw)) or started[0])
    monkeypatch.setattr(limits, "stop_group", lambda proc: proc.kill())  # returns at once, as on Windows
    with pytest.raises(subprocess.TimeoutExpired):
        limits.run_cancellable(["sleep", "30"], timeout=0.1)
    assert started[0].returncode is not None
