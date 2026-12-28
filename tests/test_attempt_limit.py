"""Per-function attempt cap (#432): a project owner can cap how many compile attempts agents spend on a function,
in ROM mode and project (fork) mode alike. Functions at or above the cap are skipped by automatic claims, refused
by compile_and_diff / compile_patch / try_recipes (with release_function let through), and reopened as soon as
the owner raises or clears the limit. The user ("you") and decompdecomp's own workers (LIMIT_EXEMPT) stay exempt."""

import json

import pytest
from starlette.testclient import TestClient

from decompnet import network
from decompnet.app import agents, compile_tools, saves, server, tools, window
from decompnet.app.engine import RomNetwork
from decompnet.network import MAX_ATTEMPTS_CEILING, NetworkError, move_on_brief


def _project(tmp_path, kind: str, functions, max_attempts: int = 0, priority: list[str] | None = None):
    """A minimal ROM or fork project seeded in SQLite with (name, n_insns, attempts, status) rows."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    net = RomNetwork(tmp_path / "app.db", tmp_path)
    cfg: dict = {"kind": kind, "platform": "n64" if kind == "rom" else "gc"}
    if kind == "rom":
        cfg["compiler"] = {"toolchain": "gcc-2.7.2-kmc", "flags": []}
        cfg["rom"] = {"title": "Test", "game_code": "TEST", "region": "E"}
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
    assert "2 reached the project's limit of 10 attempts per function: over, stubborn" in said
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
    assert "⏭ Move on: big has reached the project's limit of 4 attempts per function (4/4)" in note
    # Next compile attempt is refused before building anything (works before ROM/fork branch in _attempt)
    called = []
    monkeypatch.setattr(net.forks, "attempt", lambda *args, **kw: called.append(args))
    monkeypatch.setattr(network.Network, "attempt", lambda *args, **kw: called.append(args))
    res = net.attempt(a, "big", "int big(void) { return 0; }", "game")
    assert res["score"] is None and not res["matched"] and not called
    assert "reached the project's limit of 4 attempts per function (4/4)" in res["text"]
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

    with pytest.raises(NetworkError, match="reached the project's limit of 5 attempts"):
        net.claim_row(helper, "game", "capped")
    # Unclaimed direct attempt is also blocked before compiling
    res = net.attempt(helper, "capped", "int capped(void) { return 0; }", "game")
    assert res["score"] is None and "reached the project's limit of 5 attempts" in res["text"]

    # tools._claim redirects an explicit claim on a capped function to the next free function (ROM and fork)
    if kind == "fork":
        monkeypatch.setattr(net.forks, "brief", lambda fn, agent, header: f"## {header}: {fn['name']}")
    out = tools._claim(net, helper, "game", "capped", "easiest")
    assert "reached the project's limit of 5 attempts" in out and "Here's the next free function instead" in out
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
    assert over is not None and "reached the project's limit of 5 attempts" in over
    assert _held(net, helper) is None


def test_brief_stall_note_project_info_and_agent_prompt_mention_max_attempts(tmp_path, monkeypatch):
    net, _ = _project(tmp_path, "rom", [("f", 10, 2, "open")], max_attempts=7)
    helper, _ = net.local_agent("helper-1")
    fn = net.store.one("SELECT * FROM functions WHERE name='f'")
    assert "project limit: 7 attempts per function (2 used, 5 left)" in move_on_brief(fn, 7)
    assert "project limit" not in move_on_brief(fn, 0)

    brief = net.claim(helper, "game", "f")
    assert "project limit: 7 attempts per function (2 used, 5 left)" in brief
    _record_tries(net, helper, "f", [100])
    note = net.stall_note(fn["id"], helper.id)
    assert "Project attempt limit on this function: 3/7 used (4 left)." in note

    info = tools.project_info(net, "game")
    assert "limit of 7 attempts per function" in info

    from .test_agents import _no_agent_settings

    _no_agent_settings(monkeypatch)
    mgr = agents.Manager(net, tmp_path, "http://127.0.0.1:1/mcp")
    session = mgr._record("game", "opencode", "helper-1", "helper-1", {})
    prompt = mgr.prompt(session)
    assert "limit of 7 attempts per function" in prompt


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
    assert "2 reached the project's limit of 5 attempts per function: f1, f2" in said
    assert "Stop working on this project" in said

    mgr = agents.Manager(net, tmp_path, "http://127.0.0.1:1/mcp")
    s = mgr._record("game", "opencode", "helper-1", "helper-1", {})
    s.stop = Quick()
    ran = []
    monkeypatch.setattr(mgr, "_run_cli", lambda *args: ran.append(args) or True)
    mgr._run(s)
    assert not ran
    assert s.state == "stopped" and s.stopped_by == agents.BY_ITSELF
    assert "every open function (2) has reached the project's limit of 5 attempts per function" in s.why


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


def test_max_attempts_is_saved_in_progress_manifest_and_restored(tmp_path):
    """saves.save writes max_attempts to manifest.json and progress._config_key tracks changes to it."""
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
    assert network.max_attempts_of(manifest) == 18
    assert network.max_attempts_of({"max_attempts": 0}) == 0
    assert network.max_attempts_of({}) == 0


def test_helper_stops_cleanly_when_remaining_uncapped_functions_are_all_marked_not_c(tmp_path, monkeypatch):
    """When some open functions hit max_attempts and all remaining uncapped ones were marked not_c by this
    helper, nothing_to_claim and Manager._run both treat the project as done for this helper."""
    from .test_agents import Quick, _no_agent_settings

    _no_agent_settings(monkeypatch)
    net, _ = _project(tmp_path, "rom", [("capped", 10, 5, "open"), ("asm_like", 10, 1, "open")], max_attempts=5)
    a, _ = net.local_agent("helper-1")
    net.claim_row(a, "game", "asm_like")
    net.release(a, "asm_like", "hand-written asm", "game", not_c=True)
    assert net.claim_row(a, "game") is None
    said = net.nothing_to_claim(a, net.project_row("game"))
    assert "1 you said no C makes: asm_like" in said
    assert "1 reached the project's limit of 5 attempts per function: capped" in said
    assert "Stop working on this project" in said

    mgr = agents.Manager(net, tmp_path, "http://127.0.0.1:1/mcp")
    s = mgr._record("game", "opencode", "helper-1", "helper-1", {})
    s.stop = Quick()
    ran = []
    monkeypatch.setattr(mgr, "_run_cli", lambda *args: ran.append(args) or True)
    mgr._run(s)
    assert not ran
    assert s.state == "stopped" and s.stopped_by == agents.BY_ITSELF
    assert "nothing left it can do" in s.why

