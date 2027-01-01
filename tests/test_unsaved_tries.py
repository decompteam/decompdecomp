"""Tries that gain nothing stay in memory until something is saved anyway (Store.keep_try): each was a row that cost
20 KB of the database's log, and most of an agent's tries gain nothing. Everything that reads the tries sees them."""

import pytest

from decompnet import network
from decompnet.app.agents import Manager
from decompnet.app.engine import RomNetwork
from decompnet.app.engine.gui import LIVE_ATTEMPTS

from .test_claims import _game
from .test_repeats import _record


def _writes(net, work) -> int:
    """How many database rows `work` changes."""
    before = net.store.conn.total_changes
    work()
    return net.store.conn.total_changes - before


def _saved(net) -> list[tuple]:
    return [(r["id"], r["score"]) for r in net.store.all("SELECT id, score FROM attempts ORDER BY id")]


@pytest.fixture
def held(tmp_path):
    """A game, and an agent whose first try on f gained: 40."""
    net, pid = _game(tmp_path, [("f", 10, "open"), ("g", 10, "open")])
    agent, _ = net.local_agent("a")
    net.claim_row(agent, "game", "f")
    _record(net, agent, "f", 40, "int f(){return 1;}")
    assert _saved(net) == [(1, 40)]
    return net, pid, agent


def test_a_try_that_gains_nothing_writes_nothing_and_the_next_that_gains_saves_it(held):
    net, _, agent = held
    for score in (40, 50, None):  # no better, worse, didn't compile
        assert _writes(net, lambda: _record(net, agent, "f", score, "int f(){return 2;}")) == 0  # noqa: B023
    assert _saved(net) == [(1, 40)]
    _record(net, agent, "f", 30, "int f(){return 3;}")
    assert _saved(net) == [(1, 40), (2, 40), (3, 50), (4, None), (5, 30)] and not net.store.unsaved
    fn = net._function("f", "game")
    assert (fn["attempts"], fn["best_score"]) == (5, 30)


def test_a_try_that_cant_be_the_best_isnt_a_gain(held):
    net, _, agent = held
    fn = net._function("f", "game")
    assert _writes(net, lambda: net._record(fn, agent, 5, "int f(){return 2;}", 1, best=False)) == 0
    assert net._function("f", "game")["best_score"] == 40


def test_what_reads_the_tries_sees_the_ones_in_memory(held):
    net, pid, agent = held
    _record(net, agent, "f", 40, "int f(){return 2;}")
    fn = _record(net, agent, "f", None, "int f(){return")

    def seen():
        stall = net.stall_status(fn["id"], agent.id)
        stats = net.stats("game")
        row = next(r for r in net.function_map("game") if r["name"] == "f")
        return {"stall": (stall["compiles"], stall["no_better"], stall["no_gain"]),
                "same": net.same_score_note(fn["id"], agent.id, 40, "int f(){return 9;}").splitlines()[1:],
                "stats": (stats["agents"][0]["compiles"], stats["compiles_last_hour"]),
                "map": (row["attempts"], row["last_checked"]), "source": net.store.one(
                    "SELECT source FROM attempts WHERE function_id=? ORDER BY id DESC LIMIT 1", fn["id"], tries=True)[0],
                "total": net._function("f", "game")["attempts"] + net.unsaved_tries(pid)}

    in_memory = seen()
    assert len(net.store.unsaved) == 2 and in_memory["stall"] == (3, 2, 2)
    assert in_memory["stats"] == (3, 3) and in_memory["map"][0] == in_memory["total"] == 3
    assert in_memory["source"] == "int f(){return"
    net.store.save_tries()
    assert not net.store.unsaved and seen() == in_memory


def test_the_total_leaves_out_a_function_gone_from_the_build(held):
    net, pid, agent = held
    _record(net, agent, "f", 50, "int f(){return 2;}")
    assert net.unsaved_tries(pid) == 1
    with net.store.tx() as db:
        db.execute("UPDATE functions SET meta='{\"gone\": 1}' WHERE name='f'")
    assert net.unsaved_tries(pid) == 0


def test_the_live_view_shows_a_try_once_whether_it_is_saved_or_not(held, monkeypatch):
    net, _, agent = held
    monkeypatch.setattr(net, "overview", lambda slug: {})  # (this game has no compiler)
    _record(net, agent, "f", 50, "int f(){return 2;}")
    live = net.live("game")
    assert [(a["id"], a["score"], a["agent"]) for a in live["attempts"]] == [(1, 40, "a"), (2, 50, "a")]
    assert live["claims"][0]["attempts"] == 2
    net.store.save_tries()
    assert net.live("game")["attempts"] == live["attempts"]
    assert net.live("game", since_attempt=2)["attempts"] == []


def _many_tries(net, pid, agent, n):
    """`n` saved tries on f, and as many on a function of another project after them."""
    with net.store.tx() as db:
        other = db.execute("INSERT INTO projects(slug,name,root,config) VALUES('other','Other','/o','{}')").lastrowid
        theirs = db.execute("INSERT INTO functions(project_id,name) VALUES(?,'theirs')", (other,)).lastrowid
        mine = db.execute("SELECT id FROM functions WHERE project_id=? AND name='f'", (pid,)).fetchone()["id"]
        db.executemany("INSERT INTO attempts(function_id,agent_id,score,compiled,source,created_at) VALUES(?,?,60,1,?,?)",
                       [(fid, agent.id, "int f(){return 0;}", at) for fid in (mine, theirs) for at in range(1, n + 1)])
    return other


def test_the_counts_and_the_live_view_keep_to_the_project(held, monkeypatch):
    """Saved tries, tries in memory and another project's tries after them: each once, and only where it belongs."""
    net, pid, agent = held
    monkeypatch.setattr(net, "overview", lambda slug: {})
    other = _many_tries(net, pid, agent, LIVE_ATTEMPTS)
    second, _ = net.local_agent("b")  # only has a try in memory
    _record(net, agent, "f", 50, "int f(){return 2;}")
    _record(net, second, "f", 70, "int f(){return 3;}")
    assert len(net.store.unsaved) == 2

    def seen():
        counts = {r["agent"]: r["compiles"] for r in net.stats("game")["agents"]}
        live = net.live("game")
        return counts, [a["id"] for a in live["attempts"]], live["cut"]

    in_memory = seen()
    ids = [r["id"] for r in net.store.all("SELECT t.id FROM attempts t JOIN functions f ON f.id=t.function_id "
                                          "WHERE f.project_id=? ORDER BY t.id", pid, tries=True)]
    assert in_memory == ({"a": LIVE_ATTEMPTS + 2, "b": 1}, ids[-LIVE_ATTEMPTS:], True)
    assert {r["compiles"] for r in net._compiles_by_agent(other)} == {LIVE_ATTEMPTS}
    net.store.save_tries()
    assert not net.store.unsaved and seen() == in_memory


def test_a_project_whose_only_tries_are_in_memory_shows_them(tmp_path, monkeypatch):
    net, pid = _game(tmp_path, [("f", 10, "matched")])
    monkeypatch.setattr(net, "overview", lambda slug: {})
    agent, _ = net.local_agent("a")
    assert net.stats("game")["agents"] == [] and net.live("game")["attempts"] == []
    _record(net, agent, "f", 50, "int f(){return 2;}")
    assert net.store.unsaved and [a["score"] for a in net.live("game")["attempts"]] == [50]
    assert [r["compiles"] for r in net.stats("game")["agents"]] == [1]


def test_counting_compiles_never_reads_the_tries_rows(held, monkeypatch):
    """Each row has a try's whole C: a game with 1.4 million of them took 1.5 s to count, every 8 s."""
    net, pid, agent = held
    _many_tries(net, pid, agent, 500)
    asked = []
    read = net.store._read
    monkeypatch.setattr(net.store, "_read", lambda sql, args, single: asked.append((sql, args)) or read(sql, args, single))
    net._compiles_by_agent(pid)
    monkeypatch.undo()
    plans = [[r["detail"] for r in net.store.all("EXPLAIN QUERY PLAN " + sql, *args)] for sql, args in asked]
    counting = next(plan for (sql, _), plan in zip(asked, plans, strict=True) if "CROSS JOIN" in sql)
    assert any("SEARCH t USING COVERING INDEX idx_attempts_fn_agent_time" in step for step in counting)


def test_opening_a_project_costs_the_same_however_many_tries_it_has(held, monkeypatch):
    """The page's first poll read every try with its C to send the newest 80: 1.5 s at 1.4 million. Counted in the
    database's own steps, so a slow computer changes nothing."""
    net, pid, agent = held
    monkeypatch.setattr(net, "overview", lambda slug: {})

    def steps():
        ticks = []
        conn = net.store._reader()
        conn.set_progress_handler(lambda: ticks.append(1) and None, 100)
        try:
            net.live("game")
        finally:
            conn.set_progress_handler(None, 0)
        return len(ticks)

    _many_tries(net, pid, agent, LIVE_ATTEMPTS)
    few = steps()
    with net.store.tx() as db:
        db.execute("INSERT INTO attempts(function_id,agent_id,score,compiled,source,created_at) SELECT a.function_id,"
                   "a.agent_id,a.score,a.compiled,a.source,a.created_at FROM attempts a, attempts b LIMIT 20000")
    assert steps() < 2 * few


@pytest.mark.parametrize("how", ["release", "claim", "stopped", "quit"])
def test_they_are_saved_when_the_claim_ends_or_the_app_quits(held, tmp_path, how):
    net, _, agent = held
    _record(net, agent, "f", 50, "int f(){return 2;}")
    if how == "release":
        net.release(agent, "f", "notes", "game")
    elif how == "claim":
        net.claim_row(net.local_agent("b")[0], "game", "g")
    elif how == "stopped":
        net.release_stopped([agent.id], "it stopped")
    else:
        Manager(net, tmp_path / "home", "http://unused").shutdown()
    after = RomNetwork(tmp_path / "app.db", tmp_path)  # as the next start finds it
    assert _saved(after) == [(1, 40), (2, 50)] and after._function("f", "game")["attempts"] == 2


def test_a_transaction_that_fails_leaves_them_in_memory(held):
    net, _, agent = held
    _record(net, agent, "f", 50, "int f(){return 2;}")
    with pytest.raises(ZeroDivisionError), net.store.tx():
        net.store.save_tries()
        raise ZeroDivisionError
    assert _saved(net) == [(1, 40)] and len(net.store.unsaved) == 1
    net.store.save_tries()
    assert _saved(net) == [(1, 40), (2, 50)] and net._function("f", "game")["attempts"] == 2


def test_only_so_many_are_kept_in_memory(held, monkeypatch):
    net, _, agent = held
    monkeypatch.setattr(network, "UNSAVED_TRIES", 3)
    for i in range(4):
        _record(net, agent, "f", 50, f"int f(){{return {i};}}")
    assert len(_saved(net)) == 5 and not net.store.unsaved


def test_a_draft_autopilot_judged_is_saved_at_once(held):
    """It asks the database which drafts it tried already, after a restart too."""
    net, _, _ = held
    autopilot, _ = net.local_agent("autopilot")
    _record(net, autopilot, "g", None, "a draft")
    assert net.store.one("SELECT 1 FROM attempts WHERE agent_id=? AND source='a draft'", autopilot.id)


def test_a_removed_projects_tries_dont_reach_the_next_one(held):
    net, _, agent = held
    _record(net, agent, "f", 50, "int f(){return 2;}")
    net.remove_project("game")
    assert _saved(net) == [] and not net.store.unsaved


def test_text_the_database_would_refuse_fails_at_once(held):
    net, _, agent = held
    with pytest.raises(UnicodeEncodeError):
        _record(net, agent, "f", 50, "\ud800")
    assert not net.store.unsaved
