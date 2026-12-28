"""Per-function attempt cap (#432): a project owner can cap how many compile attempts agents spend on a function,
in ROM mode and project (fork) mode alike. Functions at or above the cap are skipped by automatic claims, refused
by compile_and_diff / compile_patch / try_recipes (with release_function let through), and reopened as soon as
the owner raises or clears the limit. The user ("you") and decompdecomp's own workers (LIMIT_EXEMPT) stay exempt."""

import json

import pytest
from starlette.testclient import TestClient

from decompnet import network
from decompnet.app import agents, collab, compile_tools, forkroom, saves, server, tools, window
from decompnet.app.engine import RomNetwork
from decompnet.network import MAX_ATTEMPTS_CEILING, NetworkError, move_on_brief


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


def _room_pair(tmp_path, kind: str, functions, *, host_cap: int = 0, monkeypatch):
    """Real host Room + host_app TestClient + linked guest RomNetwork for ROM or fork mode, without compilers."""
    if kind == "fork":
        monkeypatch.setattr(forkroom, "head", lambda _root: "deadbeef")
        monkeypatch.setattr(forkroom, "branch", lambda _root: "main")
    host, _ = _project(tmp_path / "host", kind, functions, max_attempts=host_cap)
    room = collab.Room(host, "game")
    host.rooms["game"] = room
    code = room.open_invite()
    client = TestClient(collab.host_app(host, host.rooms), base_url="https://abc.trycloudflare.com")
    joined = client.post("/collab/join?room=game", json={"invite": code, "name": "alex", "sha1": "0" * 40})
    assert joined.status_code == 200, joined.text
    token = joined.json()["token"]

    guest_fns = [(name, n_insns, 0, status) for name, n_insns, _attempts, status in functions]
    guest, _ = _project(tmp_path / "guest", kind, guest_fns)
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

