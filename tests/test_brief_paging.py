"""A brief shows assembly 500 lines at a time, and get_function reads on from where it's cut.
A function of 1,234 instructions was unwritable: the brief stopped at 500, and helpers had no way to see the rest."""
import re
from unittest.mock import MagicMock

import pytest

from decompnet import scoring
from decompnet.app import tools
from decompnet.app.forkengine import ForkEngine
from decompnet.network import Network, source_shown

from .test_claims import _game

LISTING = [f"insn_{i}" for i in range(1234)]
FN = {"id": 1, "project_id": 1, "name": "long_one", "unit": "u", "size": 4936, "status": "matched",
      "best_source": None}


def page(start: int) -> list[str]:
    """The assembly lines of the brief from `start`, with the engine's project and objdiff stood in for."""
    engine, project = MagicMock(), MagicMock()
    diff = project.diff.return_value
    diff.target_asm.return_value = "\n".join(LISTING)
    diff.literals, diff.match_percent = [], None
    project.unit.return_value.source = project.unit.return_value.scratch = None
    engine.work.return_value = ({}, project, {})
    engine._class_brief.return_value = engine._struct_brief.return_value = []
    engine._debug_brief.return_value = engine._ltcg_brief.return_value = []
    engine._method_brief.return_value = engine._unresolved_lines.return_value = []
    engine.similar.return_value = []
    engine.net.store.all.return_value = []
    engine.net.dependency_brief.return_value = engine.net.notes_for_brief.return_value = []
    engine.net.store.one.return_value = {"slug": "g", "name": "Game"}
    said = ForkEngine.brief(engine, FN, None, "VIEW", asm_start=start)
    body = said.split("```asm\n", 1)[1].split("```", 1)[0]
    return body.splitlines()


def test_first_page_says_how_to_read_on():
    first = page(0)
    assert first[:-1] == LISTING[:500]
    assert first[-1] == '... (734 more lines: get_function("long_one", asm_start=500))'


def test_later_pages_cover_the_rest_of_a_long_function():
    second, third = page(500), page(1000)
    assert second[:-1] == LISTING[500:1000]
    assert second[-1] == '... (234 more lines: get_function("long_one", asm_start=1000))'
    assert third == LISTING[1000:]


def test_a_page_past_the_end_is_empty():
    assert page(1234) == page(2000) == []


def test_get_function_passes_where_to_read_from():
    net = MagicMock()
    tools.HANDLERS["get_function"](net, "agent", "game", function="long_one", asm_start=500)
    net.get_function.assert_called_with("long_one", "game", "agent", 500)
    tools.HANDLERS["get_function"](net, "agent", "game", function="long_one")
    net.get_function.assert_called_with("long_one", "game", "agent", 0)


def test_plain_network_get_function_accepts_asm_start():
    net = object.__new__(Network)
    net._function = MagicMock(return_value=FN)
    called = {}

    def fake_brief(fn, agent, header="VIEW", asm_start=0):
        called.update(fn=fn, agent=agent, header=header, asm_start=asm_start)
        return "ok"

    net._brief = fake_brief
    assert Network.get_function(net, "long_one", "game", None, asm_start=500) == "ok"
    assert called["asm_start"] == 500
    Network.get_function(net, "long_one", "game", None, asm_start=-5)
    assert called["asm_start"] == 0


@pytest.mark.parametrize("length, pages", [(499, 1), (500, 1), (501, 2), (1000, 2), (1001, 3)])
def test_pages_join_into_the_whole_listing(length, pages):
    lines, got, start = LISTING[:length], [], 0
    for left in reversed(range(pages)):
        _, _, *shown, _ = scoring.asm_page(lines, "f", start)
        if left:
            start = int(re.search(r"asm_start=(\d+)", shown.pop()).group(1))
        got += shown
    assert got == lines


def test_a_negative_start_is_the_first_line():
    assert scoring.asm_page(LISTING, "f", -5) == scoring.asm_page(LISTING, "f", 0)


def test_a_rom_function_is_paged_too(tmp_path):
    """3,000 instructions shown whole are 25,000 tokens: more than a local model's context holds."""
    net, _ = _game(tmp_path, [("f", 1234, "open")])
    with net.store.tx() as db:
        db.execute("INSERT INTO context_versions(project_id,unit,version,header) VALUES(1,'',1,'')")
        db.execute("UPDATE projects SET config=json_set(config, '$.compiler', json('{}'))")
        db.execute("UPDATE functions SET asm=?, vram=0", ("\n".join(LISTING),))
    net.is_rom = lambda proj: False  # (its symbols and drafts are a real split's)
    first, last = net.get_function("f", "game"), net.get_function("f", "game", asm_start=1000)
    assert "insn_499\n... (734 more lines: get_function(\"f\", asm_start=500))" in first and "insn_500" not in first
    assert last.splitlines()[3:-1] == LISTING[1000:] and "context.h" not in last
    assert net.store.one("SELECT asm FROM functions")["asm"].count("\n") == 1233  # (drafts and exports read this)


def test_a_bad_asm_start_is_answered_not_raised(monkeypatch):
    monkeypatch.setattr(tools, "_invoke", lambda net, agent, slug, name, args: tools.HANDLERS[name](net, agent, slug, **args))
    said = tools.call(MagicMock(), "agent", "game", "get_function", {"function": "f", "asm_start": "0x1F4"})
    assert said.startswith("error: bad arguments for get_function") and "0x1F4" in said


def test_the_data_list_says_what_it_leaves_out():
    engine = MagicMock(DATA_LISTED=ForkEngine.DATA_LISTED)
    engine.net.store.all.return_value = []
    engine.read_data.return_value = ""
    said = ForkEngine._data_used(engine, {"id": 1, "slug": "g"}, [f"data_{i}" for i in range(14)])
    assert "- data_11" in said
    assert "- and 2 more (read_data(name) says where each is and how big): data_12, data_13" in said


def test_a_look_alikes_cut_source_says_so():
    assert source_shown("x" * 4000, "g") == ["```c", "x" * 4000, "```"]
    assert source_shown("x" * 4001, "g")[-1] == '... (cut: get_function("g") shows all of it)'
