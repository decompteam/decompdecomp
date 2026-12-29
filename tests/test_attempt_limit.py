"""Per-function attempt cap (#432): a project owner can cap how many compile attempts agents spend on a function,
in ROM mode and project (fork) mode alike. Functions at or above the cap are skipped by automatic claims, refused
by compile_and_diff / compile_patch / try_recipes (with release_function let through), and reopened as soon as
the owner raises or clears the limit. The user ("you") and decompdecomp's own workers (LIMIT_EXEMPT) stay exempt."""

import json
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from decompnet import network
from decompnet.app import agents, collab, compile_tools, forkroom, saves, server, tools, window
from decompnet.app.engine import RomNetwork
from decompnet.forks import objdiff
from decompnet.forks import project as fork_project
from decompnet.network import MAX_ATTEMPTS_CEILING, NetworkError, is_limit_exempt, move_on_brief


def _project(tmp_path, kind: str, functions, max_attempts: int = 0, priority: list[str] | None = None):
    """A minimal ROM or fork project seeded in SQLite with (name, n_insns, attempts, status) rows."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    net = RomNetwork(tmp_path / "app.db", tmp_path)
    cfg: dict = {"kind": kind, "platform": "n64" if kind == "rom" else "gc"}
    if kind == "rom":
        cfg["compiler"] = {"toolchain": "gcc-2.7.2-kmc", "flags": []}
        cfg["rom"] = {"title": "Test", "game_code": "TEST", "region": "E", "sha1": "0" * 40}
    else:
        cfg["sha1"] = "0" * 40
        cfg["origin"] = "scratch"
    if max_attempts:
        cfg["max_attempts"] = max_attempts
    if priority:
        cfg["priority"] = priority
    with net.store.tx() as db:
        pid = db.execute(
            "INSERT INTO projects(slug,name,description,arch,big_endian,root,config) VALUES(?,?,?,?,?,?,?)",
            ("game", "Game", "", "mips" if kind == "rom" else "ppc", 1, str(tmp_path), json.dumps(cfg)),
        ).lastrowid
        db.execute(
            "INSERT INTO context_versions(project_id,version,header,message,created_at) VALUES(?,1,'','init',0)",
            (pid,),
        )
        for i, (name, n_insns, attempts, status) in enumerate(functions):
            db.execute(
                "INSERT INTO functions(project_id,name,vram,rom_offset,size,n_insns,asm,relocs,status,unit,attempts) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (pid, name, 0x80001000 + i * 0x100, i * 0x100, n_insns * 4, n_insns, "jr $ra", "[]", status, "a", attempts),
            )
    return net, pid


def _room_pair(tmp_path, kind: str, functions, *, host_cap: int = 0, guest_cap: int = 0,
               priority: list[str] | None = None, monkeypatch):
    """Real host Room + host_app TestClient + linked guest RomNetwork for ROM or fork mode, without compilers."""
    if kind == "fork":
        monkeypatch.setattr(forkroom, "head", lambda _root: "deadbeef")
        monkeypatch.setattr(forkroom, "branch", lambda _root: "main")
    host, _ = _project(tmp_path / "host", kind, functions, max_attempts=host_cap, priority=priority)
    room = collab.Room(host, "game")
    host.rooms["game"] = room
    code = room.open_invite()
    client = TestClient(collab.host_app(host, host.rooms), base_url="https://abc.trycloudflare.com")
    joined = client.post("/collab/join?room=game", json={"invite": code, "name": "alex", "sha1": "0" * 40})
    assert joined.status_code == 200, joined.text
    token = joined.json()["token"]

    guest_fns = [(name, n_insns, 0, status) for name, n_insns, _attempts, status in functions]
    guest, _ = _project(tmp_path / "guest", kind, guest_fns, max_attempts=guest_cap)
    info = {"url": "https://abc.trycloudflare.com", "room": "game", "token": token, "member": "alex", "head": "deadbeef"}
    guest.link_project("game", info, client=client, start=False)
    return host, guest, client, token


def _held(net, agent):
    row = net.store.one(
        "SELECT f.name FROM claims c JOIN functions f ON f.id=c.function_id WHERE c.agent_id=?", agent.id
    )
    return row["name"] if row else None


def _fid(net, name: str) -> int:
    return net.store.one("SELECT id FROM functions WHERE name=?", name)["id"]


def _record_tries(net, agent, name: str, scores: list[int | None]) -> None:
    """Record attempts through the normal _record path so unsaved in-memory tries (Store.keep_try) are exercised."""
    fn = net.store.one("SELECT * FROM functions WHERE name=?", name)
    for i, s in enumerate(scores):
        net._record(fn, agent, s, f"int {name}(void) {{ return {i}; }}", 1)
        fn = net.store.one("SELECT * FROM functions WHERE name=?", name)


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_setting_validating_and_clearing_max_attempts(tmp_path, kind):
    net, _ = _project(tmp_path, kind, [("f", 10, 0, "open")])
    assert net.max_attempts("game") == 0
    assert net.set_max_attempts("game", 25) == 25
    assert net.max_attempts("game") == 25
    assert net.set_max_attempts("game", "40") == 40
    assert net.max_attempts("game") == 40
    assert net.set_max_attempts("game", 12.0) == 12
    assert net.set_max_attempts("game", 0) == 0
    assert "max_attempts" not in net.cfg(net.project_row("game"))
    assert net.set_max_attempts("game", 15) == 15
    assert net.set_max_attempts("game", None) == 0
    assert net.set_max_attempts("game", "") == 0
    assert net.set_max_attempts("game", MAX_ATTEMPTS_CEILING) == MAX_ATTEMPTS_CEILING

    for bad in (-1, -50, MAX_ATTEMPTS_CEILING + 1, 3.5, "abc", True, False, []):
        with pytest.raises(NetworkError, match="max attempts"):
            net.set_max_attempts("game", bad)
    assert net.max_attempts("game") == MAX_ATTEMPTS_CEILING  # refused writes leave the setting alone


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_auto_claim_skips_functions_at_or_above_max_attempts_and_reopens_when_raised(tmp_path, kind):
    """Functions that hit the cap are skipped by auto-claim even when they are smaller than untried ones,
    and immediately become claimable again when the limit is raised or cleared."""
    net, _ = _project(
        tmp_path, kind,
        [("stubborn", 4, 10, "open"), ("over", 6, 25, "open"), ("fresh", 50, 0, "open")],
        max_attempts=10,
    )
    a, _ = net.local_agent("helper-1")
    b, _ = net.local_agent("helper-2")
    assert net.claim_row(a, "game", None, "easiest")["name"] == "fresh"
    # No other function under the cap is free: auto-claim returns None
    assert net.claim_row(b, "game", None, "easiest") is None
    said = net.nothing_to_claim(b, net.project_row("game"))
    assert "2 reached the project's limit of 10 helper attempts per function: over, stubborn" in said
    assert "1 held by other agents: fresh" in said
    assert "Stop working" not in said  # fresh is only held, not capped

    # Raise the limit so stubborn (10 < 15) opens again while over (25 >= 15) stays skipped
    net.set_max_attempts("game", 15)
    assert net.claim_row(b, "game", None, "easiest")["name"] == "stubborn"

    # Clear the limit (0): over becomes claimable again
    net.set_max_attempts("game", 0)
    c, _ = net.local_agent("helper-3")
    assert net.claim_row(c, "game", None, "easiest")["name"] == "over"


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_auto_claim_counts_unsaved_in_memory_tries_against_max_attempts(tmp_path, kind):
    """Non-improving attempts sit in Store.unsaved until flushed; claim_row, priority pickup, and
    _over_compile_limit must all count them so an agent can never bypass the limit in memory."""
    net, _ = _project(tmp_path, kind, [("small", 4, 0, "open"), ("bigger", 40, 0, "open")], max_attempts=3)
    a, _ = net.local_agent("helper-1")
    net.claim_row(a, "game", "small")
    # First score 500 saves (beats NULL best); next two worse scores stay in Store.unsaved
    _record_tries(net, a, "small", [500, 600, 700])
    assert net.store.unsaved  # confirm tries are still in memory
    assert net._over_compile_limit(a, "small", "game") is not None
    # Release flushes tries; another agent auto-claiming must skip `small` and take `bigger`
    assert net.release_function(a, "small", "hit limit", "game").startswith("Released small")
    b, _ = net.local_agent("helper-2")
    assert net.claim_row(b, "game", None, "easiest")["name"] == "bigger"


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_starred_priority_and_batch_claim_respect_max_attempts(tmp_path, kind):
    net, _ = _project(
        tmp_path, kind,
        [("starred_capped", 10, 5, "open"), ("batch_capped", 8, 5, "open"), ("eligible", 10, 0, "open")],
        max_attempts=5,
        priority=["starred_capped"],
    )
    a, _ = net.local_agent("helper-1")
    # Starred function is at cap -> priority skips it and picks `eligible`
    assert net.claim_row(a, "game", None, "easiest")["name"] == "eligible"
    # _batch_more must not add `batch_capped` or `starred_capped` to the batch
    first = net.store.one("SELECT * FROM functions WHERE name='eligible'")
    assert net._batch_more(a, net.project_row("game"), first, 3) == []


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_compile_limit_stops_even_improving_compiles_and_allows_immediate_release(tmp_path, kind, monkeypatch):
    """A function that keeps making small score improvements dodges the per-claim _no_gain cap, but
    max_attempts still stops it hard, works identically in ROM and fork mode, and lets release_function
    through without push-back (even if the owner lowered max_attempts while the claim had 0 compiles)."""
    net, _ = _project(tmp_path, kind, [("big", 300, 0, "open"), ("other", 20, 0, "open")], max_attempts=4)
    a, _ = net.local_agent("helper-1")
    net.claim_row(a, "game", "big")
    # Four strictly improving compiles (would have no_gain == 0!)
    _record_tries(net, a, "big", [900, 800, 700, 600])
    # stall_note announces the limit is reached
    note = net.stall_note(_fid(net, "big"), a.id)
    assert "⏭ Move on: big has reached the project's limit of 4 helper attempts per function (4/4)" in note
    assert "release_function with notes" in note
    # Next compile attempt is refused before building anything (works before ROM/fork branch in _attempt)
    called = []
    monkeypatch.setattr(net.forks, "attempt", lambda *args, **kw: called.append(args))
    monkeypatch.setattr(network.Network, "attempt", lambda *args, **kw: called.append(args))
    res = net.attempt(a, "big", "int big(void) { return 0; }", "game")
    assert res["score"] is None and not res["matched"] and not called
    assert "reached the project's limit of 4 helper attempts per function (4/4)" in res["text"]
    assert "Call release_function now" in res["text"]
    # release_function goes through immediately despite no_better == 0
    assert net.release_function(a, "big", "hit project cap", "game").startswith("Released big")
    assert _held(net, a) is None

    # Owner lowers cap while agent already holds a function with 0 compiles on this claim -> still releases!
    with net.store.tx() as db:
        db.execute("UPDATE functions SET attempts=10 WHERE name='other'")
    net.set_max_attempts("game", 0)
    net.claim_row(a, "game", "other")
    net.set_max_attempts("game", 5)
    assert net._over_compile_limit(a, "other", "game") is not None
    assert net.release_function(a, "other", "owner lowered cap", "game").startswith("Released other")
    assert _held(net, a) is None


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_direct_unclaimed_attempt_and_explicit_claim_enforce_max_attempts_except_exempt(tmp_path, kind, monkeypatch):
    """Regular agents cannot bypass max_attempts by claiming by name or calling compile_and_diff directly
    without claiming; tools._claim redirects them to the next free function. LIMIT_EXEMPT agents ("you",
    autopilot, permuter, deep-permuter) remain exempt."""
    net, _ = _project(tmp_path, kind, [("capped", 10, 5, "open"), ("free", 20, 0, "open")], max_attempts=5)
    helper, _ = net.local_agent("helper-1")

    with pytest.raises(NetworkError, match="reached the project's limit of 5 helper attempts"):
        net.claim_row(helper, "game", "capped")
    # Unclaimed direct attempt is also blocked before compiling — and must NOT tell helper to call release_function
    res = net.attempt(helper, "capped", "int capped(void) { return 0; }", "game")
    assert res["score"] is None and "reached the project's limit of 5 helper attempts" in res["text"]
    assert "Claim another function instead." in res["text"]
    assert "release_function" not in res["text"]

    # tools._claim redirects an explicit claim on a capped function to the next free function (ROM and fork)
    if kind == "fork":
        monkeypatch.setattr(net.forks, "brief", lambda fn, agent, header: f"## {header}: {fn['name']}")
    out = tools._claim(net, helper, "game", "capped", "easiest")
    assert "reached the project's limit of 5 helper attempts" in out and "Here's the next free function instead" in out
    assert _held(net, helper) == "free"
    net.release(helper, "free", "", "game")

    # LIMIT_EXEMPT agents can still claim and aren't blocked by _over_compile_limit
    for name in network.LIMIT_EXEMPT:
        exempt, _ = net.local_agent(name)
        assert net._over_compile_limit(exempt, "capped", "game") is None
        assert net.claim_row(exempt, "game", "capped")["name"] == "capped"
        net.release(exempt, "capped", "", "game")


def test_try_recipes_hold_respects_max_attempts_in_project_mode(tmp_path):
    """compile_tools._hold gates try_recipes on _over_compile_limit, so capped fork functions stop before previews."""
    net, _ = _project(tmp_path, "fork", [("capped", 10, 5, "open")], max_attempts=5)
    helper, _ = net.local_agent("helper-1")
    fn = net.store.one("SELECT * FROM functions WHERE name='capped'")
    over = compile_tools._hold(net, helper, fn, "capped", "game")
    assert over is not None and "reached the project's limit of 5 helper attempts" in over
    assert "Claim another function instead." in over and "release_function" not in over
    assert _held(net, helper) is None


def test_unclaimed_compile_hitting_limit_omits_release_instruction_in_stall_note(tmp_path):
    """If an agent compiles a function without claiming it and hits max_attempts on that try, stall_note tells it
    to claim another function rather than calling release_function on a claim it doesn't hold."""
    net, _ = _project(tmp_path, "rom", [("unclaimed", 10, 0, "open")], max_attempts=2)
    helper, _ = net.local_agent("helper-1")
    _record_tries(net, helper, "unclaimed", [500, 400])
    note = net.stall_note(_fid(net, "unclaimed"), helper.id)
    assert "reached the project's limit of 2 helper attempts per function (2/2)" in note
    assert "Claim another function instead." in note
    assert "release_function" not in note


def test_brief_stall_note_project_info_and_agent_prompt_mention_max_attempts(tmp_path, monkeypatch):
    net, _ = _project(tmp_path, "rom", [("f", 10, 2, "open")], max_attempts=7)
    helper, _ = net.local_agent("helper-1")
    fn = net.store.one("SELECT * FROM functions WHERE name='f'")
    assert "project limit: 7 helper attempts per function (2 used, 5 left)" in move_on_brief(fn, 7)
    assert "project limit" not in move_on_brief(fn, 0)

    brief = net.claim(helper, "game", "f")
    assert "project limit: 7 helper attempts per function (2 used, 5 left)" in brief
    _record_tries(net, helper, "f", [100])
    note = net.stall_note(fn["id"], helper.id)
    assert "Project attempt limit on this function: 3/7 used (4 left)." in note

    info = tools.project_info(net, "game")
    assert "limit of 7 helper attempts per function" in info

    from .test_agents import _no_agent_settings

    _no_agent_settings(monkeypatch)
    mgr = agents.Manager(net, tmp_path, "http://127.0.0.1:1/mcp")
    session = mgr._record("game", "opencode", "helper-1", "helper-1", {})
    prompt = mgr.prompt(session)
    assert "limit of 7 helper attempts per function" in prompt


def test_nothing_to_claim_and_helper_manager_stop_cleanly_when_every_open_function_is_capped(tmp_path, monkeypatch):
    """When every open function has reached max_attempts, nothing_to_claim tells the agent to stop and
    Manager._run finishes cleanly (stopped by itself, not error-paused)."""
    from .test_agents import Quick, _no_agent_settings

    _no_agent_settings(monkeypatch)
    net, _ = _project(
        tmp_path, "rom",
        [("f1", 10, 5, "open"), ("f2", 12, 8, "open"), ("done", 10, 1, "matched")],
        max_attempts=5,
    )
    a, _ = net.local_agent("helper-1")
    assert net.claim_row(a, "game") is None
    said = net.nothing_to_claim(a, net.project_row("game"))
    assert "2 reached the project's limit of 5 helper attempts per function: f1, f2" in said
    assert "Stop working on this project" in said

    mgr = agents.Manager(net, tmp_path, "http://127.0.0.1:1/mcp")
    s = mgr._record("game", "opencode", "helper-1", "helper-1", {})
    s.stop = Quick()
    ran = []
    monkeypatch.setattr(mgr, "_run_cli", lambda *args: ran.append(args) or True)
    mgr._run(s)
    assert not ran
    assert s.state == "stopped" and s.stopped_by == agents.BY_ITSELF
    assert "every open function (2) has reached the project's limit of 5 helper attempts per function" in s.why


def test_max_attempts_http_route_and_overview(tmp_path, monkeypatch):
    """POST /api/max-attempts sets, validates and clears the limit, and GET /api/project returns it."""
    monkeypatch.setenv("DECOMP_HOME", str(tmp_path))
    (tmp_path / ".decomp").mkdir()
    port, secret = 6498, "secret"
    net = RomNetwork(tmp_path / ".decomp" / "decomp.db", tmp_path)
    mcp, _, security, _ = server.build(net, tmp_path / ".decomp", port, secret)
    app = mcp.streamable_http_app(transport_security=security, host="127.0.0.1")

    from .test_loading import tiny_game

    slug = "attempt-limit"
    tiny_game(net, slug)
    window_headers = {"User-Agent": f"Mozilla/5.0 {window.TOKEN_AGENT}{secret}"}
    post_headers = {"X-Decomp": "1"}
    with TestClient(app, base_url=f"http://127.0.0.1:{port}", headers=window_headers) as client:
        ov0 = client.get("/api/project", params={"slug": slug})
        assert ov0.status_code == 200 and ov0.json()["max_attempts"] == 0

        saved = client.post("/api/max-attempts", headers=post_headers, json={"slug": slug, "max_attempts": 15})
        assert saved.status_code == 200, saved.text
        assert saved.json()["max_attempts"] == 15
        assert client.get("/api/project", params={"slug": slug}).json()["max_attempts"] == 15

        bad = client.post("/api/max-attempts", headers=post_headers, json={"slug": slug, "max_attempts": -3})
        assert bad.status_code == 400 and "max attempts" in bad.json()["error"]
        assert net.max_attempts(slug) == 15

        bad_str = client.post("/api/max-attempts", headers=post_headers, json={"slug": slug, "max_attempts": "lots"})
        assert bad_str.status_code == 400 and "max attempts" in bad_str.json()["error"]
        assert net.max_attempts(slug) == 15

        cleared = client.post("/api/max-attempts", headers=post_headers, json={"slug": slug, "max_attempts": 0})
        assert cleared.status_code == 200 and cleared.json()["max_attempts"] == 0
        assert net.max_attempts(slug) == 0


def test_max_attempts_is_saved_in_progress_manifest_and_restored(tmp_path, monkeypatch):
    """saves.save writes max_attempts to manifest.json, progress._config_key tracks changes, and saves._apply
    restores it onto a fresh project."""
    from decompnet.app import progress

    net, _ = _project(tmp_path / "src", "rom", [("f", 10, 0, "open")], max_attempts=18)
    proj = net.project_row("game")
    k1 = progress._config_key(proj, net.cfg(proj))
    out = saves.save(net, "game", tmp_path / "saved")
    manifest = json.loads((tmp_path / "saved" / saves.MANIFEST).read_text(encoding="utf-8"))
    assert manifest["max_attempts"] == 18
    assert out["folder"] == str(tmp_path / "saved")

    net.set_max_attempts("game", 25)
    proj2 = net.project_row("game")
    assert progress._config_key(proj2, net.cfg(proj2)) != k1

    fresh, _ = _project(tmp_path / "fresh", "rom", [("f", 10, 0, "open")], max_attempts=0)
    monkeypatch.setattr(fresh, "apply_remote_layout", lambda *args: None)
    saves._apply(fresh, "game", tmp_path / "saved", manifest, lambda *_: None)
    assert fresh.max_attempts("game") == 18


def test_helper_stops_cleanly_when_remaining_uncapped_functions_are_all_marked_not_c(tmp_path, monkeypatch):
    """When some open functions hit max_attempts and all remaining uncapped ones were marked not_c by this
    helper, nothing_to_claim and Manager._run both treat the project as done, and the stop message names both
    the capped functions and the ruled-out ones."""
    from .test_agents import Quick, _no_agent_settings

    _no_agent_settings(monkeypatch)
    capped_fns = [(f"capped_{i}", 10, 5, "open") for i in range(40)]
    net, _ = _project(tmp_path, "rom", [*capped_fns, ("asm_like", 10, 1, "open")], max_attempts=5)
    a, _ = net.local_agent("helper-1")
    net.claim_row(a, "game", "asm_like")
    net.release(a, "asm_like", "hand-written asm", "game", not_c=True)
    assert net.claim_row(a, "game") is None
    said = net.nothing_to_claim(a, net.project_row("game"))
    assert "1 you said no C makes: asm_like" in said
    assert "40 reached the project's limit of 5 helper attempts per function:" in said
    assert "Stop working on this project" in said

    mgr = agents.Manager(net, tmp_path, "http://127.0.0.1:1/mcp")
    assert mgr._ruled_out("game", "helper-1") == 1
    s = mgr._record("game", "opencode", "helper-1", "helper-1", {})
    s.stop = Quick()
    ran = []
    monkeypatch.setattr(mgr, "_run_cli", lambda *args: ran.append(args) or True)
    mgr._run(s)
    assert not ran
    assert s.state == "stopped" and s.stopped_by == agents.BY_ITSELF
    assert "40 open functions reached the project's limit of 5 helper attempts per function" in s.why
    assert "and the other 1 is one it found no C makes" in s.why
    assert "the 1 open function" not in s.why

    # With no limit, _ruled_out still finds 0 when uncapped functions remain and reports the ruled-out count when all are
    net.set_max_attempts("game", 0)
    assert mgr._ruled_out("game", "helper-1") == 0
    net_only_ruled, _ = _project(tmp_path / "only-ruled", "rom", [("asm_only", 10, 0, "open")], max_attempts=0)
    a2, _ = net_only_ruled.local_agent("helper-1")
    net_only_ruled.claim_row(a2, "game", "asm_only")
    net_only_ruled.release(a2, "asm_only", "hand-written asm", "game", not_c=True)
    mgr2 = agents.Manager(net_only_ruled, tmp_path / "only-ruled", "http://127.0.0.1:1/mcp")
    assert mgr2._ruled_out("game", "helper-1") == 1
    s2 = mgr2._record("game", "opencode", "helper-1", "helper-1", {})
    s2.stop = Quick()
    monkeypatch.setattr(mgr2, "_run_cli", lambda *args: ran.append(args) or True)
    mgr2._run(s2)
    assert "the 1 open function is one it found no C makes" in s2.why


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_exempt_workers_and_user_tries_do_not_spend_helper_attempt_limit(tmp_path, kind):
    """Autopilot, permuter, deep-permuter, GUI 'you' (including unsaved in-memory tries), and progress-judge
    never spend helpers' max_attempts cap in either ROM or project mode."""
    net, _ = _project(
        tmp_path, kind,
        [("starred_fn", 10, 0, "open"), ("batch_fn", 8, 0, "open"),
         ("capped_batch_fn", 6, 2, "open"), ("other_fn", 100, 0, "open")],
        max_attempts=2,
        priority=["starred_fn"],
    )
    # Record 7 exempt attempts on starred_fn and 4 on batch_fn (well over max_attempts=2!)
    for exempt_name, scores in (
        ("autopilot", [500, 450]),
        ("permuter", [400]),
        ("deep-permuter", [350]),
        ("you", [300, 600]),  # 600 stays in Store.unsaved!
        ("progress-judge", [550]),
    ):
        ex, _ = net.local_agent(exempt_name)
        _record_tries(net, ex, "starred_fn", scores)
    for exempt_name in ("autopilot", "you"):
        ex, _ = net.local_agent(exempt_name)
        _record_tries(net, ex, "batch_fn", [500, 600])

    assert net.store.unsaved  # confirm manual non-improving tries are still in memory
    fn = net.store.one("SELECT * FROM functions WHERE name='starred_fn'")
    assert net.store.counted(fn)["attempts"] == 7
    assert net.helper_attempts(fn) == 0

    helper, _ = net.local_agent("helper-1")
    # Starred priority and explicit/auto claims still hand out starred_fn; _batch_more adds batch_fn (exempt tries
    # only) while skipping capped_batch_fn (2 helper attempts)
    assert net.claim_row(helper, "game", None, "easiest")["name"] == "starred_fn"
    first = net.store.one("SELECT * FROM functions WHERE name='starred_fn'")
    batch = net._batch_more(helper, net.project_row("game"), first, 3)
    assert [r["name"] for r in batch] == ["batch_fn"]
    net.release(helper, "batch_fn", "", "game")

    # Brief and _over_compile_limit see 0/2 helper attempts used
    assert net._over_compile_limit(helper, "starred_fn", "game") is None
    if kind == "rom":
        assert "project limit: 2 helper attempts per function (0 used, 2 left)" in net._brief(first, helper, "VIEW")

    # One helper try + another unsaved try by "you" -> still 1/2 helper attempts used
    _record_tries(net, helper, "starred_fn", [250])
    you, _ = net.local_agent("you")
    _record_tries(net, you, "starred_fn", [900])
    assert net.helper_attempts(net.store.one("SELECT * FROM functions WHERE name='starred_fn'")) == 1
    assert "Project attempt limit on this function: 1/2 used (1 left)." in net.stall_note(_fid(net, "starred_fn"), helper.id)
    assert net._over_compile_limit(helper, "starred_fn", "game") is None

    # Second helper try hits 2/2 -> blocked on next compile and skipped for other helpers (batch_fn has only exempt
    # tries so it remains claimable, while starred_fn and capped_batch_fn are both skipped)
    _record_tries(net, helper, "starred_fn", [200])
    assert net.helper_attempts(net.store.one("SELECT * FROM functions WHERE name='starred_fn'")) == 2
    assert net._over_compile_limit(helper, "starred_fn", "game") is not None
    assert net.release_function(helper, "starred_fn", "hit cap", "game").startswith("Released starred_fn")
    other_helper, _ = net.local_agent("helper-2")
    third_helper, _ = net.local_agent("helper-3")
    fourth_helper, _ = net.local_agent("helper-4")
    claimed = {
        net.claim_row(other_helper, "game", None, "easiest")["name"],
        net.claim_row(third_helper, "game", None, "easiest")["name"],
    }
    assert claimed == {"other_fn", "batch_fn"}
    assert net.claim_row(fourth_helper, "game", None, "easiest") is None


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_host_accepts_guest_match_even_at_max_attempts(tmp_path, kind, monkeypatch):
    """A room host must never refuse a match a guest already compiled just because the host's count reached
    max_attempts (ROM and fork rooms alike)."""
    host, guest, client, token = _room_pair(
        tmp_path, kind, [("func_a", 10, 5, "open"), ("func_b", 10, 0, "open")], host_cap=5, monkeypatch=monkeypatch
    )
    src = "int func_a(void) { return 1; }"

    # Direct helper compile on the host IS blocked at 5/5
    host_helper, _ = host.local_agent("host-helper-1")
    blocked = host.attempt(host_helper, "func_a", src, "game")
    assert blocked["score"] is None and not blocked["matched"]
    assert "reached the project's limit of 5 helper attempts" in blocked["text"]

    # Stub the actual compiler/judge layer (below _over_compile_limit) on both sides to return a match
    def record_match(engine, fn_name, agent, code):
        fn = engine._function(fn_name, "game")
        engine._record(fn, agent, 0, code, 1, matched=True)
        return {"text": "✅ MATCH", "score": 0, "matched": True}

    if kind == "rom":
        monkeypatch.setattr(network.Network, "attempt",
                            lambda self, agent, function, source, project=None: record_match(self, function, agent, source))
    else:
        monkeypatch.setattr(host.forks, "_attempt",
                            lambda agent, slug, function, source, *a, **kw: record_match(host, function, agent, source))
        monkeypatch.setattr(guest.forks, "_attempt",
                            lambda agent, slug, function, source, *a, **kw: record_match(guest, function, agent, source))

    # Guest compiles a match locally -> posts /collab/attempt -> host confirms and marks func_a matched
    guest_agent, _ = guest.local_agent("claude-1")
    res = guest.attempt(guest_agent, "func_a", src, "game")
    assert res["matched"] is True
    assert "Shared with the room: the host confirmed the match." in res["text"]
    assert host._function("func_a", "game")["status"] == "matched"


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_max_attempts_syncs_to_guests_and_tracks_tries_across_members(tmp_path, kind, monkeypatch):
    """The host's max_attempts holds for room guests too: synced via /collab/state and /collab/claim, starting from
    the host's helper attempt count on claim, stopping local compiles at the cap, and reporting guest compiles back
    on /collab/release so the host skips capped functions for everyone else."""
    host, guest, _client, _token = _room_pair(
        tmp_path, kind, [("func_a", 10, 0, "open"), ("func_b", 20, 0, "open")], host_cap=4, monkeypatch=monkeypatch
    )
    host_helper, _ = host.local_agent("host-helper-1")
    _record_tries(host, host_helper, "func_a", [800, 700])  # 2 host helper attempts already spent
    host_auto, _ = host.local_agent("autopilot")
    _record_tries(host, host_auto, "func_a", [900])  # exempt: must not count against the 4-attempt cap!

    # Syncing state propagates host's max_attempts to guest (without overwriting guest's local config)
    guest.links["game"].sync()
    assert guest.links["game"].max_attempts == 4
    assert guest.max_attempts("game") == 4
    assert "max_attempts" not in guest.cfg(guest.project_row("game"))
    assert guest.overview("game")["room"]["max_attempts"] == 4
    assert "limit of 4 helper attempts per function" in tools.project_info(guest, "game")

    # Guest claims func_a through the room: inherits host's 2 helper attempts
    guest_agent, _ = guest.local_agent("claude-1")
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "brief", lambda fn, agent, header: move_on_brief(
            guest.store.counted(fn), guest.effective_max_attempts(guest.project_row("game")),
            guest.helper_attempts(fn, proj=guest.project_row("game"))))
    brief = guest.claim(guest_agent, "game")
    assert "project limit: 4 helper attempts per function (2 used, 2 left)" in brief
    assert guest.helper_attempts(guest._function("func_a", "game")) == 2

    # First local compile -> 3/4; renewing the claim keeps the 3/4 count
    _record_tries(guest, guest_agent, "func_a", [600])
    assert guest.helper_attempts(guest._function("func_a", "game")) == 3
    guest.claim(guest_agent, "game", "func_a")
    assert guest.helper_attempts(guest._function("func_a", "game")) == 3
    assert "Project attempt limit on this function: 3/4 used (1 left)." in guest.stall_note(
        _fid(guest, "func_a"), guest_agent.id)

    # Second local compile -> 4/4 -> next compile refused on guest and release_function goes through
    _record_tries(guest, guest_agent, "func_a", [550])
    assert guest.helper_attempts(guest._function("func_a", "game")) == 4
    assert "has reached the project's limit of 4 helper attempts per function (4/4)" in guest.stall_note(
        _fid(guest, "func_a"), guest_agent.id)
    refused = guest.attempt(guest_agent, "func_a", "int func_a(void) { return 0; }", "game")
    assert refused["score"] is None and "reached the project's limit of 4 helper attempts" in refused["text"]

    # Releasing reports the 2 local helper compiles back to the host -> host now sees 4/4 and skips func_a!
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "attempt", lambda *a, **kw: {"score": 550, "matched": False})
    released = guest.release_function(guest_agent, "func_a", "hit room cap", "game")
    assert released.startswith("Released func_a")
    assert host.helper_attempts(host._function("func_a", "game")) == 4

    other_host_helper, _ = host.local_agent("host-helper-2")
    assert host.claim_row(other_host_helper, "game", None, "easiest")["name"] == "func_b"

    # Leaving the room restores the guest's own local setting (0)
    guest.unlink("game")
    assert guest.max_attempts("game") == 0


def test_is_limit_exempt_matches_local_and_room_prefixed_names():
    """is_limit_exempt recognizes both exact local exempt names and room-prefixed `<member>.<exempt>` names,
    without matching regular helpers (including dotted model names or a member literally named 'you')."""
    for exempt in network.LIMIT_EXEMPT:
        assert is_limit_exempt(exempt)
        assert is_limit_exempt(f"alex.{exempt}")
        assert is_limit_exempt(SimpleNamespace(name=exempt))
        assert is_limit_exempt(SimpleNamespace(name=f"alex.{exempt}"))
    for helper_name in (
        "claude-1",
        "alex.claude-1",
        "you.claude-1",
        "opencode-minimax-m3.1-flash-free--1",
        ".you",
        "a.b.you",
        "",
        None,
    ):
        assert not is_limit_exempt(helper_name)


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_guest_exempt_tries_do_not_spend_host_helper_limit(tmp_path, kind, monkeypatch):
    """A room guest's own GUI tries ('you' -> 'alex.you' on host) and exempt workers must never spend the host's
    per-function helper limit, in Python counts or SQL claim selection."""
    host, guest, client, token = _room_pair(
        tmp_path, kind,
        [("func_a", 6, 0, "open"), ("func_b", 8, 0, "open"), ("capped", 10, 3, "open")],
        host_cap=3,
        monkeypatch=monkeypatch,
    )
    headers = {"authorization": f"Bearer {token}"}

    # Guest's "you" makes 3 improving tries on func_a -> stored on host as alex.you
    for score in (900, 700, 500):
        r = client.post(
            "/collab/best?room=game",
            headers=headers,
            json={"agent": "you", "function": "func_a", "score": score, "source": f"int func_a(void) {{ return {score}; }}"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["attempts"] == 0

    # Guest's exempt workers (autopilot, permuter, saved-progress) also report improving tries on func_b
    for idx, worker in enumerate(("autopilot", "permuter", "saved-progress")):
        score = 800 - idx * 100
        r = client.post(
            "/collab/best?room=game",
            headers=headers,
            json={"agent": worker, "function": "func_b", "score": score, "source": f"int func_b(void) {{ return {score}; }}"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["attempts"] == 0

    # Host has 3 recorded attempts on func_a and func_b, yet 0 helper attempts on both!
    fn_a = host._function("func_a", "game")
    fn_b = host._function("func_b", "game")
    assert fn_a["attempts"] == 3 and fn_b["attempts"] == 3
    assert host.helper_attempts(fn_a) == 0
    assert host.helper_attempts(fn_b) == 0

    # Host /collab/state helper_attempts reports only `capped`, not func_a or func_b
    guest.links["game"].sync()
    assert guest.links["game"].host_attempts == {"capped": 3}

    # Host's own helpers still claim func_a (auto-claim SQL) and batch-claim func_b (_batch_more SQL)
    host_helper, _ = host.local_agent("host-helper-1")
    claimed = host.claim_row(host_helper, "game", None, "easiest")
    assert claimed is not None and claimed["name"] == "func_a"
    batch = host._batch_more(host_helper, host.project_row("game"), claimed, 3)
    assert [r["name"] for r in batch] == ["func_b"]

    # Guest's "you" (alex.you on host) stays exempt and can still claim `capped` (3/3 helper attempts)
    r = client.post("/collab/claim?room=game", headers=headers, json={"agent": "you", "function": "capped"})
    assert r.status_code == 200 and r.json()["function"] == "capped"
    guest.links["game"].stop()


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_guest_helper_stops_cleanly_at_host_and_guest_limits(tmp_path, kind, monkeypatch):
    """A room guest's helper stops cleanly (0 sessions, BY_ITSELF, not paused after 5 fast failures) when all
    open functions reached the host's limit, when remaining uncapped ones are ruled out as not_c, when the host
    hits the limit right before claim_function, or when the guest's own lower limit is exceeded."""
    from .test_agents import Quick, _no_agent_settings

    _no_agent_settings(monkeypatch)
    host, guest, _client, _token = _room_pair(
        tmp_path / "host-cap", kind,
        [("f1", 10, 5, "open"), ("f2", 12, 6, "open"), ("done", 10, 1, "matched")],
        host_cap=5,
        monkeypatch=monkeypatch,
    )
    guest.links["game"].sync()
    assert guest.links["game"].max_attempts == 5
    assert guest.links["game"].host_attempts == {"f1": 5, "f2": 6}

    mgr = agents.Manager(guest, tmp_path / "host-cap" / "guest", "http://127.0.0.1:1/mcp")
    assert mgr._open_under_cap("game") == (2, 2, 5)
    s = mgr._record("game", "opencode", "claude-1", "claude-1", {})
    s.stop = Quick()
    ran = []
    monkeypatch.setattr(mgr, "_run_cli", lambda *args: ran.append(args) or True)
    monkeypatch.setattr(mgr, "_build_problem", lambda _slug: None)
    mgr._run(s)
    assert not ran
    assert s.state == "stopped" and s.stopped_by == agents.BY_ITSELF
    assert "room host's limit of 5 helper attempts per function" in s.why

    # Combined host-capped + locally ruled-out (not_c): _ruled_out excludes host-capped functions too
    host2, guest2, _c2, _t2 = _room_pair(
        tmp_path / "mixed", kind,
        [("capped_host", 10, 5, "open"), ("asm_only", 10, 1, "open")],
        host_cap=5,
        monkeypatch=monkeypatch,
    )
    guest2.links["game"].sync()
    g_agent, _ = guest2.local_agent("claude-1")
    if kind == "fork":
        monkeypatch.setattr(guest2.forks, "brief", lambda fn, agent, header: f"## {header}: {fn['name']}")
    guest2.claim(g_agent, "game", "asm_only")
    guest2.release(g_agent, "asm_only", "hand-written asm", "game", not_c=True)
    mgr2 = agents.Manager(guest2, tmp_path / "mixed" / "guest", "http://127.0.0.1:1/mcp")
    assert mgr2._open_under_cap("game") == (2, 1, 5)
    assert mgr2._ruled_out("game", "claude-1") == 1
    s2 = mgr2._record("game", "opencode", "claude-1", "claude-1", {})
    s2.stop = Quick()
    ran2 = []
    monkeypatch.setattr(mgr2, "_run_cli", lambda *args: ran2.append(args) or True)
    monkeypatch.setattr(mgr2, "_build_problem", lambda _slug: None)
    mgr2._run(s2)
    assert not ran2 and s2.state == "stopped" and s2.stopped_by == agents.BY_ITSELF
    assert "1 open function reached the room host's limit of 5" in s2.why
    assert "and the other 1 is one it found no C makes" in s2.why

    # Stale guest state before session 1: host reaches 5/5 after last sync; session 1 calls claim -> gets nothing
    # -> /collab/claim refreshes host_attempts -> Manager._run stops cleanly after that single session (no pause!)
    host3, guest3, _c3, _t3 = _room_pair(
        tmp_path / "stale", kind, [("f1", 10, 4, "open")], host_cap=5, monkeypatch=monkeypatch,
    )
    guest3.links["game"].sync()
    with host3.store.tx() as db:
        db.execute("UPDATE functions SET attempts=5 WHERE name='f1'")
    mgr3 = agents.Manager(guest3, tmp_path / "stale" / "guest", "http://127.0.0.1:1/mcp")
    s3 = mgr3._record("game", "opencode", "claude-1", "claude-1", {})
    s3.stop = Quick()
    calls = []

    def session_claims_nothing(sess, _tok, _wd):
        calls.append(1)
        a, _ = guest3.local_agent(sess.agent_name)
        said = guest3.claim(a, "game")
        assert "Nothing to claim" in said and "Stop working" in said
        return True

    monkeypatch.setattr(mgr3, "_run_cli", session_claims_nothing)
    monkeypatch.setattr(mgr3, "_build_problem", lambda _slug: None)
    mgr3._run(s3)
    assert len(calls) == 1
    assert s3.state == "stopped" and s3.stopped_by == agents.BY_ITSELF

    # Guest's own lower cap (host_cap=0, guest_cap=3) stops cleanly when all host functions are >= 3
    host4, guest4, _c4, _t4 = _room_pair(
        tmp_path / "guest-cap", kind, [("f1", 10, 4, "open"), ("f2", 12, 5, "open")],
        host_cap=0, guest_cap=3, monkeypatch=monkeypatch,
    )
    guest4.links["game"].sync()
    mgr4 = agents.Manager(guest4, tmp_path / "guest-cap" / "guest", "http://127.0.0.1:1/mcp")
    assert mgr4._open_under_cap("game") == (2, 2, 3)
    s4 = mgr4._record("game", "opencode", "claude-1", "claude-1", {})
    s4.stop = Quick()
    ran4 = []
    monkeypatch.setattr(mgr4, "_run_cli", lambda *args: ran4.append(args) or True)
    monkeypatch.setattr(mgr4, "_build_problem", lambda _slug: None)
    mgr4._run(s4)
    assert not ran4 and s4.state == "stopped" and s4.stopped_by == agents.BY_ITSELF
    assert "project's limit of 3 helper attempts per function" in s4.why
    for g in (guest, guest2, guest3, guest4):
        g.links["game"].stop()


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_guest_lower_limit_enforced_on_claim(tmp_path, kind, monkeypatch):
    """A room guest's own lower max_attempts is sent on /collab/claim so the host skips functions at or above
    min(host_cap, guest_cap) (including starred priority functions), while never letting a guest weaken a stricter
    host limit."""
    host, guest, _client, _token = _room_pair(
        tmp_path, kind,
        [("high_tries", 4, 5, "open"), ("mid_tries", 8, 4, "open"), ("low_tries", 20, 1, "open")],
        host_cap=0,
        guest_cap=3,
        priority=["high_tries"],
        monkeypatch=monkeypatch,
    )
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "brief", lambda fn, agent, header: f"## {header}: {fn['name']}")

    guest_agent, _ = guest.local_agent("claude-1")
    # Host has no limit (0), guest has 3 -> auto-claim skips high_tries (even though starred!) and mid_tries
    brief = guest.claim(guest_agent, "game")
    assert "low_tries" in brief and _held(guest, guest_agent) == "low_tries"
    guest.release(guest_agent, "low_tries", "done", "game")

    # Explicit claim on high_tries (5 >= 3) is refused by host, and tools._claim redirects a fresh helper to low_tries
    guest_agent2, _ = guest.local_agent("claude-2")
    with pytest.raises(NetworkError, match="reached the project's limit of 3 helper attempts"):
        guest.claim(guest_agent2, "game", "high_tries")
    redirected = tools._claim(guest, guest_agent2, "game", "high_tries", "easiest")
    assert "reached the project's limit of 3 helper attempts" in redirected
    assert _held(guest, guest_agent2) == "low_tries"
    guest.release(guest_agent2, "low_tries", "done", "game")

    # Host's own helper (no local limit) still claims starred high_tries
    host_helper, _ = host.local_agent("host-helper-1")
    assert host.claim_row(host_helper, "game", None, "easiest")["name"] == "high_tries"
    host.release(host_helper, "high_tries", "", "game")

    # Host cap 5 + guest cap 3 -> guest still skips mid_tries (4 >= 3) and gets low_tries
    host.set_max_attempts("game", 5)
    guest_agent3, _ = guest.local_agent("claude-3")
    assert "low_tries" in guest.claim(guest_agent3, "game")
    guest.release(guest_agent3, "low_tries", "done", "game")

    # Host cap 2 + guest cap 10 -> guest cannot weaken host cap: all functions except low_tries (1 < 2) skipped,
    # and once low_tries hits 2, host returns nothing left with limit explanation
    host.set_max_attempts("game", 2)
    guest.set_max_attempts("game", 10)
    guest_agent4, _ = guest.local_agent("claude-4")
    with pytest.raises(NetworkError, match="reached the project's limit of 2 helper attempts"):
        guest.claim(guest_agent4, "game", "mid_tries")
    with host.store.tx() as db:
        db.execute("UPDATE functions SET attempts=2 WHERE name='low_tries'")
    said = guest.claim(guest_agent4, "game")
    assert "Nothing to claim" in said and "reached the project's limit of 2 helper attempts" in said
    assert "Stop working on this project" in said
    guest.links["game"].stop()


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_guest_compiles_preserved_on_helper_stop_and_pause(tmp_path, kind, monkeypatch):
    """Stopping or pausing a room guest helper (Manager.stop -> Manager._release) sends its accumulated claim
    compiles to the host so repeated claim -> compile -> stop rounds never lose tries."""
    from .test_agents import _no_agent_settings

    _no_agent_settings(monkeypatch)
    host, guest, _client, _token = _room_pair(
        tmp_path, kind, [("func_a", 6, 0, "open"), ("func_b", 20, 0, "open")],
        host_cap=12, monkeypatch=monkeypatch,
    )
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "brief", lambda fn, agent, header: f"## {header}: {fn['name']}")

    mgr = agents.Manager(guest, tmp_path / "guest", "http://127.0.0.1:1/mcp")
    for round_no in range(1, 4):
        s = mgr._record("game", "opencode", f"claude-{round_no}", f"claude-{round_no}", {})
        s.state = "working"
        agent, _ = guest.local_agent(s.agent_name)
        assert "func_a" in guest.claim(agent, "game", "func_a")
        # 4 local compiles (including non-improving unsaved tries that never hit /collab/best)
        _record_tries(guest, agent, "func_a", [900, 950, None, 980])
        mgr.stop(s.id)
        assert host.helper_attempts(host._function("func_a", "game")) == round_no * 4

    # All 12 compiles reached the host -> func_a is now capped (12/12) and host helpers skip it
    host_helper, _ = host.local_agent("host-helper-1")
    assert host.claim_row(host_helper, "game", None, "easiest")["name"] == "func_b"
    guest.links["game"].stop()


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_guest_compiles_renew_host_lease_and_survive_lease_expiry(tmp_path, kind, monkeypatch):
    """Guest compiles renew the host's claim lease and report live tries (both improving and non-improving/error),
    without double-counting on release or renewal; if the host's claim expired anyway (e.g. network drop), releasing
    still credits the guest's tries while rejecting unclaimed or already-released reports."""
    host, guest, client, token = _room_pair(
        tmp_path, kind, [("func_a", 10, 0, "open"), ("func_b", 12, 0, "open")],
        host_cap=10, monkeypatch=monkeypatch,
    )
    headers = {"authorization": f"Bearer {token}"}
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "brief", lambda fn, agent, header: f"## {header}: {fn['name']}")

    guest_agent, _ = guest.local_agent("claude-1")
    guest.claim(guest_agent, "game", "func_a")

    # Stub only the local compile step so the real room reporting hooks in JudgeMixin._attempt / ForkEngine.attempt run
    scores = iter([500, 700, None])

    def fake_local_compile(engine, fn_name, agent, code):
        score = next(scores)
        fn = engine._function(fn_name, "game")
        engine._record(fn, agent, score, code, 1)
        return {"text": "compiled", "score": score, "matched": False}

    if kind == "rom":
        monkeypatch.setattr(
            network.Network, "attempt",
            lambda self, agent, function, source, project=None: fake_local_compile(self, function, agent, source),
        )
    else:
        monkeypatch.setattr(
            guest.forks, "_attempt",
            lambda agent, slug, function, source, *a, **kw: fake_local_compile(guest, function, agent, source),
        )

    # Backdate host claim expiry to nearly expired -> each compile (improving, worse, error) must renew it AND count
    for expected in (1, 2, 3):
        with host.store.tx() as db:
            db.execute("UPDATE claims SET expires_at=? WHERE function_id=?", (time.time() + 60, _fid(host, "func_a")))
        guest.attempt(guest_agent, "func_a", f"int func_a(void) {{ return {expected}; }}", "game")
        guest.links["game"].flush_reports()
        claim = host.store.one("SELECT expires_at FROM claims WHERE function_id=?", _fid(host, "func_a"))
        assert claim is not None and claim["expires_at"] > time.time() + 600
        assert host.helper_attempts(host._function("func_a", "game")) == expected

    # Renewing the claim on the guest after live try reports must NOT double-count on guest
    guest.claim(guest_agent, "game", "func_a")
    assert guest.helper_attempts(guest._function("func_a", "game")) == 3

    # Releasing must NOT double-count the 3 tries that already reached the host
    _, claim1_id = guest._room_claim_report(guest.links["game"], guest._function("func_a", "game"), guest_agent)
    assert claim1_id
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "attempt", lambda *a, **kw: {"score": 500, "matched": False})
    guest.release(guest_agent, "func_a", "done", "game")
    assert host.helper_attempts(host._function("func_a", "game")) == 3

    # Anti-abuse: reporting tries without a claim_id, or replaying a closed claim_id after release, adds 0 on host
    r_after = client.post("/collab/tries?room=game", headers=headers,
                          json={"agent": "claude-1", "function": "func_a", "compiles": 9, "claim_id": claim1_id})
    assert r_after.status_code == 200 and host.helper_attempts(host._function("func_a", "game")) == 3
    r_no_id = client.post("/collab/tries?room=game", headers=headers,
                          json={"agent": "claude-1", "function": "func_b", "compiles": 9})
    assert r_no_id.status_code == 200 and host.helper_attempts(host._function("func_b", "game")) == 0

    # Lease expiry fallback: guest claims func_b, makes 4 local compiles without live reports, host expires claim
    guest2, _ = guest.local_agent("claude-2")
    guest.claim(guest2, "game", "func_b")
    _record_tries(guest, guest2, "func_b", [800, 850, 900, None])
    _, claim2_id = guest._room_claim_report(guest.links["game"], guest._function("func_b", "game"), guest2)
    assert claim2_id
    with host.store.tx() as db:
        db.execute("UPDATE claims SET expires_at=0 WHERE function_id=?", (_fid(host, "func_b"),))
        host._expire_claims(db)
    assert host.store.one("SELECT 1 FROM claims WHERE function_id=?", _fid(host, "func_b")) is None

    # Guest releasing after host expiry still credits all 4 tries AND clears guest's local claim cleanly
    said = guest.release(guest2, "func_b", "network came back", "game")
    assert said.startswith("Released func_b")
    assert _held(guest, guest2) is None
    assert host.helper_attempts(host._function("func_b", "game")) == 4

    # Re-sending the same closed claim_id after release does NOT double-count
    r_dup = client.post("/collab/tries?room=game", headers=headers,
                        json={"agent": "claude-2", "function": "func_b", "compiles": 4, "claim_id": claim2_id})
    assert r_dup.status_code == 200 and host.helper_attempts(host._function("func_b", "game")) == 4

    # Out-of-order /collab/tries(compiles=2) arriving before /collab/best(compiles=1) counts 2, not 3
    guest3, _ = guest.local_agent("claude-3")
    guest.claim(guest3, "game", "func_a")
    _, claim3_id = guest._room_claim_report(guest.links["game"], guest._function("func_a", "game"), guest3)
    assert claim3_id
    r_t = client.post("/collab/tries?room=game", headers=headers,
                      json={"agent": "claude-3", "function": "func_a", "compiles": 2, "claim_id": claim3_id})
    assert r_t.status_code == 200 and host.helper_attempts(host._function("func_a", "game")) == 5
    r_b = client.post(
        "/collab/best?room=game", headers=headers,
        json={"agent": "claude-3", "function": "func_a", "score": 300, "source": "int func_a(void) { return 3; }",
              "compiles": 1, "claim_id": claim3_id},
    )
    assert r_b.status_code == 200 and host.helper_attempts(host._function("func_a", "game")) == 5
    r_rel3 = client.post(
        "/collab/release?room=game", headers=headers,
        json={"agent": "claude-3", "function": "func_a", "notes": "done", "compiles": 2, "claim_id": claim3_id},
    )
    assert r_rel3.status_code == 200 and host.helper_attempts(host._function("func_a", "game")) == 5

    # Real older guest (from before this PR): only sends /collab/best and /collab/release without compiles or claim_id;
    # its improving bests still count through _record and release does not double-count.
    r_old_claim = client.post("/collab/claim?room=game", headers=headers,
                              json={"agent": "old-guest-1", "function": "func_a"})
    assert r_old_claim.status_code == 200 and r_old_claim.json()["function"] == "func_a"
    r_old_best = client.post(
        "/collab/best?room=game", headers=headers,
        json={"agent": "old-guest-1", "function": "func_a", "score": 200, "source": "int func_a(void) { return 4; }"},
    )
    assert r_old_best.status_code == 200 and host.helper_attempts(host._function("func_a", "game")) == 6
    r_old_rel = client.post(
        "/collab/release?room=game", headers=headers,
        json={"agent": "old-guest-1", "function": "func_a", "notes": "old guest"},
    )
    assert r_old_rel.status_code == 200 and host.helper_attempts(host._function("func_a", "game")) == 6
    guest.links["game"].stop()


def test_fork_release_restoring_best_source_does_not_spend_attempt(tmp_path, monkeypatch):
    """In project (fork) mode, releasing a function whose last compile was worse than its best restores the best
    source into the file without recording a new attempt or spending another helper attempt."""
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    src_file = root / "src" / "unit.c"
    src_file.write_text("int func_a(void) {\n    return 0;\n}\n", encoding="utf-8")
    (root / "objdiff.json").write_text(json.dumps({
        "units": [{"name": "unit", "target_path": "expected/unit.o", "base_path": "build/unit.o",
                   "metadata": {"source_path": "src/unit.c"}}],
    }), encoding="utf-8")

    net = RomNetwork(tmp_path / "app.db", tmp_path)
    cfg = {"kind": "fork", "platform": "gc", "origin": "scratch", "max_attempts": 3}
    with net.store.tx() as db:
        pid = db.execute(
            "INSERT INTO projects(slug,name,description,arch,big_endian,root,config) VALUES(?,?,?,?,?,?,?)",
            ("game", "Game", "", "ppc", 1, str(root), json.dumps(cfg)),
        ).lastrowid
        db.execute(
            "INSERT INTO context_versions(project_id,version,header,message,created_at) VALUES(?,1,'','init',0)",
            (pid,),
        )
        for i, (name, insns) in enumerate((("func_a", 10), ("func_b", 20))):
            db.execute(
                "INSERT INTO functions(project_id,name,vram,rom_offset,size,n_insns,asm,relocs,status,unit,attempts,meta) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, name, 0x80001000 + i * 0x100, i * 0x100, insns * 4, insns, "", "[]", "open", "unit", 0,
                 json.dumps({"symbol": name})),
            )

    def fake_diff(_self, _unit, symbol):
        text = src_file.read_text(encoding="utf-8")
        pct = 80.0 if "return 1;" in text else 40.0 if "return 2;" in text else 10.0
        return objdiff.FunctionDiff(
            symbol=symbol, match_percent=pct, rows=[], target_size=40,
            unit_scores={symbol: pct}, order=[symbol], ops={symbol: []},
        )

    monkeypatch.setattr(fork_project.ForkProject, "diff", fake_diff)
    monkeypatch.setattr(net.forks, "_build_unit", lambda proj, fp, unit: (True, ""))
    monkeypatch.setattr(net.forks, "_baseline", lambda proj, fp, unit, text: ({"func_a": 10.0}, True))
    monkeypatch.setattr(net.forks, "_remember", lambda *a, **kw: None)

    helper, _ = net.local_agent("claude-1")
    net.claim_row(helper, "game", "func_a")

    # Try #1: 80% match -> becomes best_source
    best_code = "int func_a(void) {\n    return 1;\n}"
    res1 = net.attempt(helper, "func_a", best_code, "game")
    assert not res1["matched"] and res1["score"] == 200
    assert net.helper_attempts(net._function("func_a", "game")) == 1

    # Try #2: 40% match -> worse than best
    worse_code = "int func_a(void) {\n    return 2;\n}"
    res2 = net.attempt(helper, "func_a", worse_code, "game")
    assert not res2["matched"] and res2["score"] == 600
    assert net.helper_attempts(net._function("func_a", "game")) == 2

    # Put the worse code on disk to verify release actually rewrites & restores best_source into src/unit.c
    src_file.write_text(worse_code + "\n", encoding="utf-8")

    # Release must restore best_source on disk WITHOUT recording a 3rd attempt
    said = net.release(helper, "func_a", "leaving best version", "game")
    assert said.startswith("Released func_a")
    assert "return 1;" in src_file.read_text(encoding="utf-8")
    fn_after = net._function("func_a", "game")
    assert fn_after["attempts"] == 2
    assert net.helper_attempts(fn_after) == 2

    # With max_attempts=3 and only 2 helper attempts used, another helper still claims func_a once func_b is taken
    other, _ = net.local_agent("codex-1")
    third, _ = net.local_agent("codex-2")
    assert {
        net.claim_row(other, "game", None, "easiest")["name"],
        net.claim_row(third, "game", None, "easiest")["name"],
    } == {"func_a", "func_b"}


def _stub_guest_local_compile(kind: str, guest, scores_iter, monkeypatch):
    """Stub only the local compiler/diff call on `guest` so real claim/attempt/room hooks execute."""
    def fake_local_compile(fn_name, agent, code):
        score = next(scores_iter)
        fn = guest._function(fn_name, "game")
        # Replicate local auto-claim behavior of Network.attempt / ForkEngine._attempt when unclaimed.
        with guest.store.tx() as db:
            guest._expire_claims(db)
            claim = db.execute("SELECT agent_id FROM claims WHERE function_id=?", (fn["id"],)).fetchone()
            if claim is None and fn["status"] != "matched":
                now = time.time()
                db.execute("INSERT INTO claims VALUES(?,?,?,?)", (fn["id"], agent.id, now, now + guest.claim_ttl))
                guest._event(db, fn["project_id"], agent.id, "claim", fn["name"])
            elif claim is not None and claim["agent_id"] != agent.id:
                raise NetworkError(f"{fn['name']} is claimed by {guest._agent_name(claim['agent_id'])}")
        guest._record(fn, agent, score, code, 1)
        return {"text": "compiled", "score": score, "matched": False}

    if kind == "rom":
        monkeypatch.setattr(
            network.Network, "attempt",
            lambda self, agent, function, source, project=None: fake_local_compile(function, agent, source),
        )
    else:
        monkeypatch.setattr(
            guest.forks, "_attempt",
            lambda agent, slug, function, source, *a, **kw: fake_local_compile(function, agent, source),
        )


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_host_restart_and_lease_expiry_reclaim_never_double_count_guest_tries(tmp_path, kind, monkeypatch):
    """Finding #1: restarting the host mid-claim (and re-claiming after host lease expiry while the guest still
    holds its local claim) must persist counted guest tries in SQLite so 6 + 1 compiles count as 7, never 13."""
    host, guest, _client, _token = _room_pair(
        tmp_path, kind, [("func_a", 10, 0, "open"), ("func_b", 12, 0, "open")],
        host_cap=20, monkeypatch=monkeypatch,
    )
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "brief", lambda fn, agent, header: f"## {header}: {fn['name']}")

    guest_agent, _ = guest.local_agent("claude-1")
    guest.claim(guest_agent, "game", "func_a")
    # 6 compiles before host restart (mix of errors, non-improving, and one improving best at #3)
    # Note: func_a has 10 instructions (stall_budget=3, compile_limit=6), so include improving tries along the way
    # to test both improving and non-improving reports without hitting the per-claim _no_gain limit.
    _stub_guest_local_compile(
        kind, guest,
        iter([None, None, 700, None, 650, None, None, 600, None]),
        monkeypatch,
    )
    for i in range(1, 7):
        res = guest.attempt(guest_agent, "func_a", f"int func_a(void) {{ return {i}; }}", "game")
        assert "Not compiled:" not in res["text"]
        guest.links["game"].flush_reports()
        assert host.helper_attempts(host._function("func_a", "game")) == i
        assert guest.helper_attempts(guest._function("func_a", "game")) == i

    # Simulate a full host restart: brand-new RomNetwork + Room + TestClient on the same SQLite DB
    host2 = RomNetwork(tmp_path / "host" / "app.db", tmp_path / "host")
    room2 = collab.Room(host2, "game")
    host2.rooms["game"] = room2
    client2 = TestClient(collab.host_app(host2, host2.rooms), base_url="https://abc.trycloudflare.com")
    guest.links["game"].client = client2

    # 7th compile (non-improving) after host restart -> MUST be 7, not 13!
    res7 = guest.attempt(guest_agent, "func_a", "int func_a(void) { return 7; }", "game")
    assert "Not compiled:" not in res7["text"]
    guest.links["game"].flush_reports()
    assert host2.helper_attempts(host2._function("func_a", "game")) == 7
    assert guest.helper_attempts(guest._function("func_a", "game")) == 7

    # 8th compile (improving best) after host restart -> MUST be 8, not 9 or 14!
    res8 = guest.attempt(guest_agent, "func_a", "int func_a(void) { return 8; }", "game")
    assert "Not compiled:" not in res8["text"]
    guest.links["game"].flush_reports()
    assert host2.helper_attempts(host2._function("func_a", "game")) == 8
    assert guest.helper_attempts(guest._function("func_a", "game")) == 8

    # Now expire the host's claim while guest still holds its local claim, then guest re-claims and compiles again
    with host2.store.tx() as db:
        db.execute("UPDATE claims SET expires_at=0 WHERE function_id=?", (_fid(host2, "func_a"),))
        host2._expire_claims(db)
    assert host2.store.one("SELECT 1 FROM claims WHERE function_id=?", _fid(host2, "func_a")) is None

    # Guest re-claims on host (host creates a new claim event) while guest keeps its same local claim_id
    guest.claim(guest_agent, "game", "func_a")
    guest.attempt(guest_agent, "func_a", "int func_a(void) { return 9; }", "game")
    guest.links["game"].flush_reports()
    assert host2.helper_attempts(host2._function("func_a", "game")) == 9
    assert guest.helper_attempts(guest._function("func_a", "game")) == 9

    # Release must keep the count at exactly 9 (stub restore attempt only during release)
    orig_fork_attempt = guest.forks.attempt
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "attempt", lambda *a, **kw: {"score": 600, "matched": False})
    guest.release(guest_agent, "func_a", "done", "game")
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "attempt", orig_fork_attempt)
    assert host2.helper_attempts(host2._function("func_a", "game")) == 9

    # A separate second claim on func_a by the same guest gets a fresh claim_id and counts new tries cleanly
    guest.claim(guest_agent, "game", "func_a")
    _stub_guest_local_compile(kind, guest, iter([None, None]), monkeypatch)
    guest.attempt(guest_agent, "func_a", "int func_a(void) { return 10; }", "game")
    guest.attempt(guest_agent, "func_a", "int func_a(void) { return 11; }", "game")
    guest.links["game"].flush_reports()
    assert host2.helper_attempts(host2._function("func_a", "game")) == 11
    assert guest.helper_attempts(guest._function("func_a", "game")) == 11
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "attempt", lambda *a, **kw: {"score": 600, "matched": False})
    guest.release(guest_agent, "func_a", "second claim done", "game")
    assert host2.helper_attempts(host2._function("func_a", "game")) == 11
    guest.links["game"].stop()


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_guest_unclaimed_compiles_count_and_enforce_limit(tmp_path, kind, monkeypatch):
    """Finding #2: calling compile_and_diff on a room guest without calling claim_function first must count every
    compile on both guest and host and stop at max_attempts instead of allowing endless failing compiles."""
    host, guest, _client, _token = _room_pair(
        tmp_path, kind, [("func_a", 10, 0, "open"), ("func_b", 12, 0, "open")],
        host_cap=3, monkeypatch=monkeypatch,
    )
    guest.links["game"].sync()
    assert guest.links["game"].max_attempts == 3

    guest_agent, _ = guest.local_agent("claude-1")
    _stub_guest_local_compile(kind, guest, iter([None] * 10), monkeypatch)

    # Never call guest.claim(): compile directly 3 times, verify immediate local + host counting, then 4th refused!
    for i in range(1, 4):
        res = guest.attempt(guest_agent, "func_a", f"int func_a(void) {{ return {i}; }}", "game")
        assert res["score"] is None and not res["matched"]
        assert "Not compiled:" not in res["text"]
        assert guest.helper_attempts(guest._function("func_a", "game")) == i
        guest.links["game"].flush_reports()
        assert host.helper_attempts(host._function("func_a", "game")) == i

    # 4th compile is refused on the guest immediately (at 3/3)
    refused = guest.attempt(guest_agent, "func_a", "int func_a(void) { return 4; }", "game")
    assert refused["score"] is None and "reached the project's limit of 3 helper attempts" in refused["text"]
    assert host.helper_attempts(host._function("func_a", "game")) == 3

    # Releasing drops the guest's local claim cleanly even though the host never held a claim, and preserves 3/3
    said = guest.release_function(guest_agent, "func_a", "hit limit without claiming", "game")
    assert said.startswith("Released func_a")
    assert _held(guest, guest_agent) is None
    assert host.helper_attempts(host._function("func_a", "game")) == 3
    assert guest.helper_attempts(guest._function("func_a", "game")) == 3

    # A second helper on the guest cannot compile func_a unclaimed either — limit still holds after release!
    guest_agent2, _ = guest.local_agent("claude-2")
    refused2 = guest.attempt(guest_agent2, "func_a", "int func_a(void) { return 5; }", "game")
    assert refused2["score"] is None and "reached the project's limit of 3 helper attempts" in refused2["text"]
    assert host.helper_attempts(host._function("func_a", "game")) == 3
    guest.links["game"].stop()


@pytest.mark.parametrize("kind", ["rom", "fork"])
def test_room_state_omits_attempts_without_limit_and_sends_incremental_deltas(tmp_path, kind, monkeypatch):
    """Finding #3: /collab/state omits helper_attempts when neither host nor guest has a limit; when a limit is
    active (host max_attempts > 0 or guest lim=1), it sends the snapshot once and only incremental deltas on
    subsequent polls, with clean recovery on host restart."""
    fns = [(f"fn_{i}", 10, i + 1, "open") for i in range(10)]
    host, guest, client, token = _room_pair(tmp_path, kind, fns, host_cap=0, guest_cap=0, monkeypatch=monkeypatch)
    headers = {"authorization": f"Bearer {token}"}

    # 1. Neither host nor guest has a limit -> no helper_attempts, no delta, no cursor, and _helper_attempts not called
    called = []
    orig_snapshot = host.rooms["game"]._helper_attempts
    monkeypatch.setattr(host.rooms["game"], "_helper_attempts",
                        lambda **kw: (called.append(1), orig_snapshot(**kw))[1])
    st0 = client.get("/collab/state?room=game&fresh=1", headers=headers).json()
    assert st0["max_attempts"] == 0
    assert "helper_attempts" not in st0
    assert "helper_attempts_delta" not in st0
    assert "attempts_cursor" not in st0
    assert not called

    # 2. Guest sets a local limit (lim=1) -> Link.sync() requests snapshot once, then incremental deltas only!
    guest.set_max_attempts("game", 20)
    st1 = client.get("/collab/state?room=game&fresh=1&lim=1", headers=headers).json()
    assert len(called) == 1
    assert st1["helper_attempts"] == {f"fn_{i}": i + 1 for i in range(10)}
    cursor1 = st1["attempts_cursor"]
    assert cursor1

    # Next poll with unchanged counts sends neither full map nor delta (and does not rebuild snapshot)
    st2 = client.get(f"/collab/state?room=game&e={st1['e']}&lim=1&ac={cursor1}", headers=headers).json()
    assert len(called) == 1
    assert "helper_attempts" not in st2
    assert "helper_attempts_delta" not in st2
    assert st2["attempts_cursor"] == cursor1

    # One function gets a new helper try (including unsaved in-memory try) -> delta contains ONLY that function!
    host_helper, _ = host.local_agent("host-helper-1")
    _record_tries(host, host_helper, "fn_3", [500, 600])  # 600 stays in Store.unsaved
    assert host.store.unsaved
    st3 = client.get(f"/collab/state?room=game&e={st2['e']}&lim=1&ac={cursor1}", headers=headers).json()
    assert len(called) == 1
    assert "helper_attempts" not in st3
    assert st3["helper_attempts_delta"] == {"fn_3": 6}
    cursor3 = st3["attempts_cursor"]
    assert cursor3 != cursor1

    # An exempt try on fn_4 must NOT show up in helper_attempts_delta
    host_you, _ = host.local_agent("you")
    _record_tries(host, host_you, "fn_4", [900])
    st4 = client.get(f"/collab/state?room=game&e={st3['e']}&lim=1&ac={cursor3}", headers=headers).json()
    assert "helper_attempts" not in st4 and "helper_attempts_delta" not in st4

    # Matching fn_2 sends a 0 removal delta for fn_2 only
    with host.store.tx() as db:
        db.execute("UPDATE functions SET status='matched', matched_source='int fn_2(){}' WHERE name='fn_2'")
    st5 = client.get(f"/collab/state?room=game&e={st4['e']}&lim=1&ac={st4['attempts_cursor']}", headers=headers).json()
    assert "helper_attempts" not in st5
    assert st5["helper_attempts_delta"] == {"fn_2": 0}

    # Verify Link.sync() applies initial snapshot and incremental deltas end-to-end
    guest.links["game"].sync()
    assert guest.links["game"].host_attempts["fn_3"] == 6
    assert "fn_2" not in guest.links["game"].host_attempts
    assert guest.links["game"].host_attempts["fn_0"] == 1
    _record_tries(host, host_helper, "fn_7", [400])
    guest.links["game"].sync()
    assert guest.links["game"].host_attempts["fn_7"] == 9
    assert guest.links["game"].host_attempts["fn_3"] == 6

    # Turning the limit on at the host (with guest local cap cleared) activates sync seamlessly
    guest.set_max_attempts("game", 0)
    guest.links["game"].sync()  # neither side has a limit -> cleared
    assert guest.links["game"].host_attempts == {}
    assert guest.links["game"]._attempts_cursor is None

    host.set_max_attempts("game", 15)
    guest.links["game"].sync()  # host cap active -> guest fetches full snapshot once
    assert guest.links["game"].max_attempts == 15
    assert guest.links["game"].host_attempts["fn_7"] == 9
    assert guest.links["game"]._attempts_cursor is not None

    # After host restart (new epoch), a guest passing its old cursor receives a fresh snapshot
    host2 = RomNetwork(tmp_path / "host" / "app.db", tmp_path / "host")
    host2.rooms["game"] = collab.Room(host2, "game")
    client2 = TestClient(collab.host_app(host2, host2.rooms), base_url="https://abc.trycloudflare.com")
    st_restart = client2.get(
        f"/collab/state?room=game&e={st5['e']}&ac={guest.links['game']._attempts_cursor}", headers=headers,
    ).json()
    assert "helper_attempts" in st_restart
    assert st_restart["helper_attempts"]["fn_7"] == 9
    assert st_restart["attempts_cursor"] != guest.links["game"]._attempts_cursor
    guest.links["game"].stop()


def test_local_helper_attempts_map_scans_unsaved_once_instead_of_per_row(tmp_path, monkeypatch):
    """Finding #4: _local_helper_attempts_map reads store.unsaved_counts() once up front (O(N + M)) rather than
    calling store.counted() per row (O(N * M)), while staying exact with unsaved tries and exempt tries."""
    fns = [(f"fn_{i}", 10, i % 5, "open") for i in range(60)]
    net, _ = _project(tmp_path, "rom", fns, max_attempts=0)
    helper, _ = net.local_agent("helper-1")
    you, _ = net.local_agent("you")
    # Seed saved bests first, then add non-improving tries so all 3 stay in Store.unsaved simultaneously.
    _record_tries(net, helper, "fn_0", [500])
    _record_tries(net, you, "fn_1", [500])
    _record_tries(net, helper, "fn_0", [600, 700])
    _record_tries(net, you, "fn_1", [600])
    assert len(net.store.unsaved) == 3

    counted_calls = 0
    unsaved_calls = 0
    orig_counted = net.store.counted
    orig_unsaved = net.store.unsaved_counts

    def spy_counted(row):
        nonlocal counted_calls
        counted_calls += 1
        return orig_counted(row)

    def spy_unsaved():
        nonlocal unsaved_calls
        unsaved_calls += 1
        return orig_unsaved()

    monkeypatch.setattr(net.store, "counted", spy_counted)
    monkeypatch.setattr(net.store, "unsaved_counts", spy_unsaved)

    rows = net.store.all("SELECT id, name, attempts FROM functions ORDER BY id")
    counts = net._local_helper_attempts_map(rows)
    assert counted_calls == 0
    assert unsaved_calls == 1
    by_name = {r["name"]: counts[r["id"]] for r in rows}
    assert by_name["fn_0"] == 3  # 0 initial + 3 helper tries (2 in memory)
    assert by_name["fn_1"] == 1  # 1 initial + 2 exempt 'you' tries (excluded)
    assert by_name["fn_2"] == 2
    assert by_name["fn_5"] == 0


@pytest.mark.parametrize("renamer", ["guest", "host"])
@pytest.mark.parametrize("host_cap", [10, 20])
def test_room_mid_claim_rename_does_not_double_count_guest_tries(tmp_path, renamer, host_cap, monkeypatch):
    """Renaming a function mid-claim in ROM mode (whether initiated by the guest helper or on the host) must keep
    the persisted claim session keyed by function_id so 5 compiles + rename + 1 compile counts as 6 (never refused
    at 10/10 with limit 10, never saved as 10 or 11 on the host)."""
    host, guest, _client, _token = _room_pair(
        tmp_path, "rom",
        [("func_80001000", 40, 0, "open"), ("func_80001100", 40, 0, "open")],
        host_cap=host_cap, monkeypatch=monkeypatch,
    )
    for engine in (host, guest):
        pid = engine.project_row("game")["id"]
        with engine.store.tx() as db:
            db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                       (pid, "func_80001000", 0x80001000, 160, "func"))
            db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                       (pid, "func_80001100", 0x80001100, 160, "func"))

    guest_agent, _ = guest.local_agent("claude-1")
    guest.claim(guest_agent, "game", "func_80001000")
    _stub_guest_local_compile(
        "rom", guest,
        iter([900, 950, None, 800, None, 750]),
        monkeypatch,
    )

    for i in range(1, 6):
        res = guest.attempt(guest_agent, "func_80001000", f"int func_80001000(void) {{ return {i}; }}", "game")
        assert "Not compiled:" not in res["text"]
        guest.links["game"].flush_reports()
        assert host.helper_attempts(host._function("func_80001000", "game")) == i
        assert guest.helper_attempts(guest._function("func_80001000", "game")) == i

    # Rename the function mid-claim (either from the guest or directly on the host followed by sync)
    if renamer == "guest":
        said = guest.rename_symbol(guest_agent, "game", "func_80001000", "my_func")
        assert said.startswith("✅")
    else:
        host_agent, _ = host.local_agent("host-helper-1")
        said = host.rename_symbol(host_agent, "game", "func_80001000", "my_func")
        assert said.startswith("✅")
        guest.links["game"].sync()

    # After rename, BOTH helper_attempts and helper_attempts_map MUST still show 5 (not 10!)
    fn_guest = guest._function("my_func", "game")
    assert guest.helper_attempts(fn_guest) == 5
    assert guest.helper_attempts_map([fn_guest], host_cap)[fn_guest["id"]] == 5
    assert host.helper_attempts(host._function("my_func", "game")) == 5

    # 6th compile succeeds (not refused with 10/10 when host_cap=10) and counts as 6 on both sides (not 11!)
    res6 = guest.attempt(guest_agent, "my_func", "int my_func(void) { return 6; }", "game")
    assert "Not compiled:" not in res6["text"]
    guest.links["game"].flush_reports()
    assert guest.helper_attempts(guest._function("my_func", "game")) == 6
    assert host.helper_attempts(host._function("my_func", "game")) == 6

    # Releasing keeps the exact count of 6 on the host
    rel = guest.release(guest_agent, "my_func", "done after rename", "game")
    assert rel.startswith("Released my_func")
    assert host.helper_attempts(host._function("my_func", "game")) == 6
    assert guest.helper_attempts(guest._function("my_func", "game")) == 6
    guest.links["game"].stop()


def test_room_mid_claim_rename_then_immediate_release_keeps_exact_count(tmp_path, monkeypatch):
    """5 compiles + rename + immediate release (no 6th compile) must save 5 on the host, never 10."""
    host, guest, _client, _token = _room_pair(
        tmp_path, "rom", [("func_80001000", 40, 0, "open")], host_cap=10, monkeypatch=monkeypatch,
    )
    for engine in (host, guest):
        pid = engine.project_row("game")["id"]
        with engine.store.tx() as db:
            db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                       (pid, "func_80001000", 0x80001000, 160, "func"))

    guest_agent, _ = guest.local_agent("claude-1")
    guest.claim(guest_agent, "game", "func_80001000")
    _stub_guest_local_compile("rom", guest, iter([900, None, 850, None, 800]), monkeypatch)
    for i in range(1, 6):
        guest.attempt(guest_agent, "func_80001000", f"int func_80001000(void) {{ return {i}; }}", "game")
    guest.links["game"].flush_reports()
    assert host.helper_attempts(host._function("func_80001000", "game")) == 5

    assert guest.rename_symbol(guest_agent, "game", "func_80001000", "renamed_fn").startswith("✅")
    assert guest.release(guest_agent, "renamed_fn", "releasing right after rename", "game").startswith("Released")
    assert host.helper_attempts(host._function("renamed_fn", "game")) == 5
    guest.links["game"].stop()


@pytest.mark.parametrize("kind", ["rom", "fork"])
@pytest.mark.parametrize("host_cap", [10, 20])
def test_room_guest_restart_preserves_manual_mcp_claim_session_without_double_counting(
    tmp_path, kind, host_cap, monkeypatch,
):
    """When the guest app restarts while an outside agent (manual MCP) holds a claim, release_local_claims
    keeps the manual MCP claim and its persisted room_claim_sessions row survives restart, so 5 compiles +
    guest restart + 1 compile counts as 6 on both guest and host (never refused as 10/10, never counted as 11),
    for both claimed and unclaimed-auto-claim sessions in ROM and project modes."""
    host, guest, client, _token = _room_pair(
        tmp_path, kind,
        [("func_a", 40, 0, "open"), ("func_b", 40, 0, "open"), ("func_c", 40, 0, "open")],
        host_cap=host_cap, monkeypatch=monkeypatch,
    )
    if kind == "fork":
        monkeypatch.setattr(guest.forks, "brief", lambda fn, agent, header: f"## {header}: {fn['name']}")

    # Register two manual MCP agents (origin='manual-mcp', kept across restart) and one local helper (released)
    tok_a = guest.register_agent("manual-1", "you", origin="manual-mcp")
    manual_a = guest.authenticate(tok_a)
    tok_c = guest.register_agent("manual-2", "you", origin="manual-mcp")
    manual_c = guest.authenticate(tok_c)
    local_helper, _ = guest.local_agent("claude-1")

    guest.claim(manual_a, "game", "func_a")
    guest.claim(local_helper, "game", "func_b")
    _stub_guest_local_compile(
        kind, guest,
        iter([900, None, 850, None, 800, 900, None, 850, None, 800]),
        monkeypatch,
    )

    # 5 compiles on claimed func_a and 5 compiles on unclaimed-auto-claimed func_c before restart
    for i in range(1, 6):
        res_a = guest.attempt(manual_a, "func_a", f"int func_a(void) {{ return {i}; }}", "game")
        assert "Not compiled:" not in res_a["text"]
    for i in range(1, 6):
        res_c = guest.attempt(manual_c, "func_c", f"int func_c(void) {{ return {i}; }}", "game")
        assert "Not compiled:" not in res_c["text"]
    guest.links["game"].flush_reports()
    assert host.helper_attempts(host._function("func_a", "game")) == 5
    assert host.helper_attempts(host._function("func_c", "game")) == 5

    # Clean guest app shutdown (flushes unsaved tries and stops link)
    guest.store.save_tries()
    guest.links["game"].stop()

    # Full guest app restart on the same SQLite DB
    guest2 = RomNetwork(tmp_path / "guest" / "app.db", tmp_path / "guest")
    freed = guest2.release_local_claims("the app restarted")
    assert freed == ["func_b"]  # local helper claim released; manual MCP claims kept!
    assert _held(guest2, manual_a) == "func_a"
    assert _held(guest2, manual_c) == "func_c"

    info = json.loads(guest2.project_row("game", sync=False)["config"])["link"]
    guest2.link_project("game", info, client=client, start=False, sync=False)
    guest2.links["game"].sync()

    # Both helper_attempts and helper_attempts_map MUST still report 5 (not 10!)
    fn_a2 = guest2._function("func_a", "game")
    fn_c2 = guest2._function("func_c", "game")
    assert guest2.helper_attempts(fn_a2) == 5
    assert guest2.helper_attempts(fn_c2) == 5
    counts_map = guest2.helper_attempts_map([fn_a2, fn_c2], host_cap)
    assert counts_map[fn_a2["id"]] == 5 and counts_map[fn_c2["id"]] == 5

    # 6th compile on both func_a and func_c succeeds (not refused at 10/10) and totals 6 on both sides (not 11!)
    _stub_guest_local_compile(kind, guest2, iter([750, 750]), monkeypatch)
    res_a6 = guest2.attempt(manual_a, "func_a", "int func_a(void) { return 6; }", "game")
    res_c6 = guest2.attempt(manual_c, "func_c", "int func_c(void) { return 6; }", "game")
    assert "Not compiled:" not in res_a6["text"]
    assert "Not compiled:" not in res_c6["text"]
    guest2.links["game"].flush_reports()
    assert guest2.helper_attempts(guest2._function("func_a", "game")) == 6
    assert host.helper_attempts(host._function("func_a", "game")) == 6
    assert guest2.helper_attempts(guest2._function("func_c", "game")) == 6
    assert host.helper_attempts(host._function("func_c", "game")) == 6

    # Releasing both keeps 6 on host and removes the persisted sessions cleanly
    if kind == "fork":
        monkeypatch.setattr(guest2.forks, "attempt", lambda *a, **kw: {"score": 750, "matched": False})
    assert guest2.release(manual_a, "func_a", "done after restart", "game").startswith("Released func_a")
    assert guest2.release(manual_c, "func_c", "done after restart", "game").startswith("Released func_c")
    assert host.helper_attempts(host._function("func_a", "game")) == 6
    assert host.helper_attempts(host._function("func_c", "game")) == 6
    assert guest2.store.one("SELECT COUNT(*) AS n FROM room_claim_sessions")["n"] == 0
    guest2.links["game"].stop()




