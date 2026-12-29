"""Fakematches (fakematch.py): C that reaches the game's bytes through a trick that steers the compiler is named where
a match is announced and in the polishing brief, rewrites and edits of matched functions cannot add one, and the
permuter doesn't judge a rewrite that adds one. The checks are narrow: the genuine idioms they look like (hardware
`volatile`, empty loop bodies, a macro's `do { } while (0)`, single-exit `do { ... break; } while (0)`, parallel
subscripts `m[i * 4 + 0]`, empty aggregate initialisers `{ {}, {} }`, pointer-cast writes `*(void **)p = p;`) pass."""

import json
import random
from types import SimpleNamespace

import pytest

from decompnet import fakematch, permuter, scoring
from decompnet.app import agents, deep_permuter, permute, tools
from decompnet.app.engine import RomNetwork
from decompnet.forks.project import ForkProject
from decompnet.network import NetworkError

from .test_app_engine import CLAMP
from .test_rom import ROM, built  # noqa: F401  (fixture that builds the demo ROM)


def body(*lines: str) -> str:
    return "s32 f(s32 a, s32 b) {\n" + "".join(f"    {line}\n" for line in lines) + "    return a;\n}\n"


@pytest.mark.parametrize("line, what", [
    ("volatile s32 v = a;", fakematch.VOLATILE),
    ("s32 * volatile p = 0;", fakematch.VOLATILE),
    ("do { a++; } while (0);", fakematch.DO_WHILE_0),
    ("do { switch (a) { case 1: break; } } while (0);", fakematch.DO_WHILE_0),
    ("do { while (a) { if (b) break; } } while (0);", fakematch.DO_WHILE_0),
    ("do { while (a) if (b) break; } while (0);", fakematch.DO_WHILE_0),
    ("do { while (a) break; } while (0);", fakematch.DO_WHILE_0),
    ("do { for (a = 0; a < b; a++) if (b) break; } while (0);", fakematch.DO_WHILE_0),
    ("do { while (a) if (b) { break; } } while (0);", fakematch.DO_WHILE_0),
    ("do { while (a) if (b) a++; else break; } while (0);", fakematch.DO_WHILE_0),
    ("do { do break; while (a); } while (0);", fakematch.DO_WHILE_0),
    ("do { switch (a) case 1: break; } while (0);", fakematch.DO_WHILE_0),
    ("do { while (a) done: break; } while (0);", fakematch.DO_WHILE_0),
    ("if (0) { a = 2; }", fakematch.CONSTANT_IF),
    ("if (1) { a = 2; }", fakematch.CONSTANT_IF),
    ("if (a) { }", fakematch.EMPTY_IF),
    ("if (a) ;", fakematch.EMPTY_IF),
    ("if (a) b++; else ;", fakematch.EMPTY_IF),
    ("if (a) b++; else { }", fakematch.EMPTY_IF),
    ("a++; { }", fakematch.EMPTY_BLOCK),
    ("a++; ;", fakematch.BARE_SEMICOLON),
    ("a = a;", fakematch.SELF_ASSIGN),
    ("if (a) a = a;", fakematch.SELF_ASSIGN),
    ("if (a) b++; else b = b;", fakematch.SELF_ASSIGN),
    ("switch (a) { case 1: a = a; }", fakematch.SELF_ASSIGN),
    ("s->x = s->x;", fakematch.SELF_ASSIGN),
    ("t[a] = t[a];", fakematch.SELF_ASSIGN),
    ("b = a + 0;", fakematch.PLUS_ZERO),
    ("b = m[i] + 0;", fakematch.PLUS_ZERO),
    ("b = a * 1;", fakematch.TIMES_ONE),
    ('asm("nop");', fakematch.ASM),
    ("_asm { nop }", fakematch.ASM),
    ("__asm { nop }", fakematch.ASM),
])
def test_each_trick_is_named_on_its_line(line, what):
    found = fakematch.findings(body("b = 1;", line))
    assert [(f.line, f.what) for f in found] == [(3, what[0])]


def test_first_statement_empty_block_and_bare_semicolon_are_caught():
    """Right after the function's opening `{`, `_prev` is empty: an empty `{}` or bare `;` there is still caught."""
    assert [(f.line, f.what) for f in fakematch.findings("void f(void) { {} return; }\n")] == [
        (1, fakematch.EMPTY_BLOCK[0])]
    assert [(f.line, f.what) for f in fakematch.findings("void f(void) { ; return; }\n")] == [
        (1, fakematch.BARE_SEMICOLON[0])]
    assert [(f.line, f.what) for f in fakematch.findings("void f(void) {\n    {}\n    return;\n}\n")] == [
        (2, fakematch.EMPTY_BLOCK[0])]
    assert [(f.line, f.what) for f in fakematch.findings("void f(void) {\n    ;\n    return;\n}\n")] == [
        (2, fakematch.BARE_SEMICOLON[0])]


@pytest.mark.parametrize("line", [
    "*(volatile u8 *)0xA4600010 = a;",  # a hardware register, through a pointer
    "volatile u32 *reg = (volatile u32 *)0xA4600010;",
    "volatile u32 *p, *q;",
    "extern volatile u32 REG;",  # external hardware register, not a local
    "volatile extern u32 REG;",
    "extern volatile u32 REG1, REG2;",
    "extern volatile u32 get_reg(void);",
    "extern s32 * volatile g_reg;",
    "typedef volatile u32 vu32;",
    "volatile s32 (*fn)(s32);",
    "volatile s32 (*arr)[4];",
    "volatile s32 (&ref_arr)[4] = g_arr;",
    "volatile int &ref = r;",  # C++ volatile reference
    "const volatile int &cref = r;",
    "b = (volatile s32)a;",  # a cast, not a local
    "b = static_cast<volatile s32>(a);",
    "while (*(u8 *)b++) ;",  # an empty loop body
    "for (;;) { if (a) break; }",
    "switch (a) { case 1: ; default: break; }",
    "do { if (!a) break; g(); } while (0);",  # structured single-exit cleanup
    "do { if (!a) { break; } g(); } while (0);",
    "do { while (a) if (b) a++; break; } while (0);",  # direct break after unbraced inner loop
    "do { while (a) ; break; } while (0);",
    "do { if (a) do { break; } while (b); else break; } while (0);",
    "do { if (a) { while (b) break; } if (b) break; } while (0);",
    "struct S arr[2] = { {}, {} };",  # nested empty aggregate initialisers
    "struct S grid[2][2] = { { {} } };",
    "struct Local { volatile s32 busy; };",  # local struct member, not a volatile local
    "*(void **)p = p;",  # pointer-cast LHS write, not self-assignment
    "if (a) *(void **)p = p;",
    "m[i * 4 + 0] = 1.0f;",  # parallel matrix/buffer subscripts
    "buf[i + 0] = a;",
    "a[i * 1] = b;",
    "b = sizeof(s32) * 1;",
    "return +0;",
    "b = 1.0e+0;",
    "b = a + 0x10 + 0.5f;",  # neither is `+ 0`
    "b = a * 10 * 1.5f;",
    "b = (a == a);",
    "s32 t[2] = { 0 };",
    'register s32 r asm("r4") = a;',  # a register variable, where the project uses them
    'register s32 r asm("$a0") = a;',
    'register s32 r asm("$4") = a;',  # MIPS's numeric form
    'register s32 r asm("$31");',
    'register s32 r asm("$zero");',
    'register s32 r asm("$0");',
    "for (a = a; a; a--) ;",  # not a statement of its own
    "/* volatile s32 x; if (0) { } */",  # comments and strings aren't code
    'b = (s32)"x = x;";',
])
def test_the_genuine_idioms_they_look_like_pass(line):
    assert fakematch.findings(body(line)) == []


def test_only_function_bodies_are_looked_at():
    """A macro's own `do { } while (0)` is the idiom; a struct's `volatile` member and data initialisers aren't a
    function's code."""
    source = ("#define CALL(x) do { g(x); } while (0)\n"
              "#define TWICE(x) \\\n    do { g(x); g(x); } while (0)\n"
              "typedef struct { volatile s32 busy; } Dma;\n"
              "static s32 table[] = { 1, 2 };\n"
              "void f(void) { CALL(1); }\n")
    assert fakematch.findings(source) == []


def test_only_the_branch_of_a_conditional_the_compiler_sees_is_looked_at():
    """`#if 0` and `#elif 0` never reach the compiler, so their `#else` is scanned; `#ifdef`'s unknown condition keeps
    its first branch so split headers stay balanced without claiming to know macro values."""
    source = """#if 0
void g(void) { volatile s32 x; }
#elif 0
void skipped(void) { volatile s32 w; }
#else
void kept(void) { s32 a; a = a; }
#endif
#ifdef DEBUG
void h(s32 a) {
#else
void h(s32 a, s32 b) {
#endif
    volatile s32 y;
}
#if 0
void dead_a(void) { volatile s32 p; }
#elif UNKNOWN_MACRO
void branch_b(void) { s32 q; q = q + 0; }
#else
void branch_c(void) { volatile s32 r; }
#endif
"""
    assert [(f.line, f.what) for f in fakematch.findings(source)] == [
        (6, fakematch.SELF_ASSIGN[0]),
        (13, fakematch.VOLATILE[0]),
        (18, fakematch.PLUS_ZERO[0]),
    ]


def test_functions_inside_extern_c_namespaces_and_cpp_qualifier_chains_are_looked_at():
    source = """extern "C" {
void k(void) { volatile s32 z; }
}
namespace game::audio {
void m(void) { s32 q; q = q; }
}
class Foo final {
    volatile int field;
};
void Foo::bar() const noexcept {
    volatile int v = 0;
}
void Foo::baz() override {
    int x = 1;
    x = x;
}
void Foo::qux() const volatile && noexcept(true) override final {
    int y = 1 + 0;
}
"""
    assert [(f.line, f.what) for f in fakematch.findings(source)] == [
        (2, fakematch.VOLATILE[0]),
        (5, fakematch.SELF_ASSIGN[0]),
        (11, fakematch.VOLATILE[0]),
        (15, fakematch.SELF_ASSIGN[0]),
        (18, fakematch.PLUS_ZERO[0]),
    ]


def test_the_fork_judge_takes_the_same_register_variables_as_genuine():
    """One pattern (fakematch.REGISTER_VARIABLE) for both: MIPS's `asm("$4")` and `asm("$zero")` aren't inline asm."""
    from decompnet.app.forkengine import _CHEAT, _strip_comments

    for form in ('"r4"', '"$a0"', '"$4"', '"$31"', '"$zero"', '"$0"'):
        assert not _CHEAT.search(_strip_comments(f"register int x asm({form});")), form
    for bad in ('asm("nop");', '_asm { nop }', 'asm("$99");'):
        assert _CHEAT.search(_strip_comments(bad)), bad


def test_a_variant_adds_a_trick_only_when_it_has_more_than_its_base():
    base = body("b = a + 0;")
    assert not fakematch.added(base, body("b = a + 0;", "a++;"))
    assert fakematch.added_findings(base, body("b = a + 0;", "a++;")) == []
    assert fakematch.added(base, body("b = a + 0;", "b = b + 0;"))  # one more of the same kind
    # pre-existing `+ 0` + newly added `volatile`: only `volatile` is blamed
    added_vol = fakematch.added_findings(base, body("b = a + 0;", "volatile s32 v = b;"))
    assert [(f.line, f.what) for f in added_vol] == [(3, fakematch.VOLATILE[0])]
    assert not fakematch.added(body("volatile s32 v = b;"), body("s32 v = b;"))  # taking one out is the goal
    # `register` is genuine where a codebase uses it, so a match isn't told about it; adding one steers allocation
    assert fakematch.findings(body("register s32 c = b;")) == []
    assert fakematch.added(body("s32 c = b;"), body("register s32 c = b;"))
    added_reg = fakematch.added_findings(body("s32 c = b;"), body("register s32 c = b;"))
    assert [(f.line, f.what) for f in added_reg] == [(2, fakematch.REGISTER[0])]
    assert "register" in fakematch.listing(added_reg)
    # pre-existing `+ 0` + newly added `register`: only `register` is listed, never empty and never blaming `+ 0`
    added_reg_only = fakematch.added_findings(base, body("b = a + 0;", "register s32 c = b;"))
    assert [(f.line, f.what) for f in added_reg_only] == [(3, fakematch.REGISTER[0])]
    assert not fakematch.added(body("register s32 c = b;"), body("register s32 c = b + 1;"))


def test_counts_per_occurrence_and_per_declarator():
    """Tricks are counted per occurrence/declarator, not once per line: splitting a multi-declarator line into two
    lines is not an added trick, and packing extra tricks onto an existing line is caught."""
    # Splitting `volatile s32 x, y;` or `register s32 x, y;` onto two lines preserves the declarator count (2 == 2)
    vol_one = body("volatile s32 x, y;")
    vol_two = body("volatile s32 x;", "volatile s32 y;")
    assert len(fakematch.findings(vol_one)) == 2 and len(fakematch.findings(vol_two)) == 2
    assert not fakematch.added(vol_one, vol_two) and fakematch.added_findings(vol_one, vol_two) == []
    assert not fakematch.added(vol_two, vol_one)
    assert fakematch.added(body("volatile s32 x;"), vol_one)

    reg_one = body("register s32 x, y;")
    reg_two = body("register s32 x;", "register s32 y;")
    assert not fakematch.added(reg_one, reg_two) and fakematch.added_findings(reg_one, reg_two) == []
    assert not fakematch.added(reg_two, reg_one)
    assert fakematch.added(body("register s32 x;"), reg_one)

    # Extra occurrences on the SAME line are caught
    assert fakematch.added(body("a = a;"), body("a = a; a = a; a = a;"))
    tripled = fakematch.added_findings(body("a = a;"), body("a = a; a = a; a = a;"))
    assert len(tripled) == 3 and "(x3)" in fakematch.listing(tripled)
    assert fakematch.added(body("b = a + 0;"), body("b = a + 0 + 0;"))
    assert fakematch.added(body("a++; { }"), body("a++; { } { }"))
    assert fakematch.added(body("a++; ;"), body("a++; ; ;"))

    # Mixed pointer/value declarators, initialisers with commas, and `for (` init clauses
    assert len(fakematch.findings(body("volatile s32 *p, x;"))) == 1
    assert len(fakematch.findings(body("volatile s32 x, *p;"))) == 1
    assert len(fakematch.findings(body("s32 * volatile p, * volatile q;"))) == 2
    assert len(fakematch.findings(body("s32 * volatile p, *q;"))) == 1
    assert len(fakematch.findings(body("volatile s32 * volatile p;"))) == 1
    assert len(fakematch.findings(body("volatile s32 a = f(1, 2), b[2] = { 3, 4 };"))) == 2
    assert len(fakematch.findings(body("volatile Vec2 v(a * b);"))) == 1
    assert len(fakematch.findings(body("extern volatile u32 REG; volatile s32 x;"))) == 1
    assert len(fakematch.findings(body("for (volatile s32 i = 0, j = 0; i < a; i++) { }"))) == 2
    assert not fakematch.added(body("for (register s32 i = 0, j = 0; i < a; i++) { }"),
                               body("register s32 i;", "register s32 j;", "for (i = 0; i < a; i++) { }"))


def test_a_match_note_names_the_tricks_and_says_how_to_replace_them():
    assert fakematch.note(body("b++;"), "AGAIN") == ""
    text = fakematch.note(body("volatile s32 v = a;", "a = a;"), "AGAIN")
    assert "line 2: `volatile` on a local" in text and "line 3: a self-assignment" in text
    assert 'guide("rules")' in text and text.endswith("AGAIN")
    many = fakematch.note(body(*(["a = a;", "b++;"] * (fakematch.SHOWN + 2))), "AGAIN")
    assert "and 2 more" in many


def test_every_helper_is_pointed_to_the_rules_guide_without_inflating_up_front_prompt(tmp_path, monkeypatch):
    """`rules` is an on-demand guide pointed to from every prompt and guide, not stuffed into `up_front` (which
    pushed 16K local-context API helpers past their request budget)."""
    rules = tools.guide_text("rules")
    assert "rules" in tools.GUIDES and "## Fakematches" in rules
    assert "Nothing checks these" not in rules
    for platform, kind in (("n64", "rom"), ("ps2", "rom"), ("gc", "fork"), ("pc", "fork")):
        front = tools.up_front(platform, kind, "")
        assert "## Fakematches" not in front, (platform, kind)
        assert "rules" in front, (platform, kind)
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    manager = agents.Manager(net, tmp_path, "http://127.0.0.1:1/mcp")
    session = agents.Session("1", "claude", "claude-1", "p", "claude-1", {})
    monkeypatch.setattr(net, "overview", lambda slug: {
        "kind": "fork", "origin": "scratch", "title": "Game", "platform": "pc", "platform_name": "Windows PC",
        "compiler": {"toolchain": ""}})
    assert 'guide("rules")' in manager._prompt(session)
    monkeypatch.setattr(net, "overview", lambda slug: {
        "kind": "rom", "title": "Game", "platform": "n64", "compiler": {"toolchain": "gcc-2.7.2-kmc"}})
    assert 'guide("rules")' in manager._prompt(session)


def test_api_agent_on_16k_rom_context_stays_within_budget(tmp_path, monkeypatch):
    """Compiler-free regression test for local 16K-context API helpers on an N64 KMC ROM project: keeping `rules`
    on demand leaves comfortable headroom below 16384 * 3 bytes across multi-turn tool output and a 400 trim retry."""
    import httpx

    from decompnet.agents import api

    net, agent = _rom_net(tmp_path, monkeypatch)
    big_asm = "\n".join(f"  8000{k:04x}: addiu $sp, $sp, -0x20  # instr {k}" for k in range(180))
    monkeypatch.setattr(net, "get_function", lambda name, slug, ag, start=0: f"FUNCTION {name}\n{big_asm}\n")
    manager = agents.Manager(net, tmp_path, "http://127.0.0.1:1/mcp")
    script = iter([
        {"tool_calls": [{"id": str(k), "type": "function", "function": {
            "name": "get_function", "arguments": json.dumps({"function": "fn_a" if k % 2 == 0 else "fn_b"})}}]}
        for k in range(6)
    ] + [{"content": "done"}])
    sizes, refused = [], []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 16384}})
        size = len(request.content)
        if size > 30000 and not refused:
            refused.append(size)
            return httpx.Response(400, json={"error": {"message": "the request exceeds the available context size"}})
        sizes.append(size)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": None} | next(script)}]})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    s = agents.Session("api-16k", "api", "Test", "rom", agent.name,
                       {"base_url": "http://127.0.0.1:8080/v1", "model": "local"})
    assert api.API.run(manager, s, agent) is True
    assert len(sizes) == 7 and max(sizes) < 16384 * 3 and refused


def _rom_net(tmp_path, monkeypatch):
    """A minimal compiler-free ROM project whose judge always scores `source` as a 100% match."""
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    with net.store.tx() as db:
        pid = db.execute(
            "INSERT INTO projects(slug,name,description,arch,big_endian,root,config) VALUES(?,?,?,?,?,?,?)",
            ("rom", "ROM", "", "mips", 1, str(tmp_path), json.dumps({
                "kind": "rom", "platform": "n64",
                "compiler": {"toolchain": "gcc-2.7.2-kmc", "flags": []},
                "rom": {"title": "ROM", "game_code": "NROM", "region": "E", "size": 1024}})),
        ).lastrowid
        db.execute("INSERT INTO context_versions(project_id, version, header, message, created_at) VALUES(?,1,'','s',0)",
                   (pid,))
        db.execute("INSERT INTO functions(project_id,name,size,n_insns,status,unit) VALUES(?,?,32,8,'open','u')",
                   (pid, "fn_a"))
        db.execute("INSERT INTO functions(project_id,name,size,n_insns,status,unit) VALUES(?,?,32,8,'open','u')",
                   (pid, "fn_b"))
    monkeypatch.setattr(net, "_compile", lambda *a, **k: SimpleNamespace(ok=True, obj=b"obj", log=""))
    monkeypatch.setattr(net, "_evaluate", lambda *a, **k: (SimpleNamespace(), True, []))
    monkeypatch.setattr(net, "_target_obj", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(scoring, "diff", lambda *a, **k: scoring.DiffResult(0, 800, [], True))
    agent, _ = net.local_agent("claude-work-1")
    return net, agent


def test_rom_match_note_saves_match_and_never_names_polish_only_make_readable(tmp_path, monkeypatch):
    """Compiler-free check: ROM match with a trick is still saved and named, and ROM_AGAIN tells matching helpers
    to use add_note (not make_readable, which #475 scopes to POLISH_ONLY)."""
    net, agent = _rom_net(tmp_path, monkeypatch)
    clean_src = "s32 fn_a(s32 x) {\n    return x + 1;\n}\n"
    clean_out = net.compile_and_diff(agent, "fn_a", clean_src, "rom")
    assert clean_out.startswith("✅ MATCH") and "fakematch" not in clean_out.lower()

    trick_src = "s32 fn_b(s32 x) {\n    x = x;\n    return x + 1;\n}\n"
    trick_out = net.compile_and_diff(agent, "fn_b", trick_src, "rom")
    assert trick_out.startswith("✅ MATCH")
    assert "a self-assignment" in trick_out and "add_note" in trick_out
    assert "make_readable" not in trick_out
    assert net._function("fn_b", "rom")["status"] == "matched"


def test_readable_lists_tricks_and_refuses_added_tricks_including_register(tmp_path, monkeypatch):
    """Compiler-free check: polishing briefs list tricks to remove, and submit refuses new tricks—including
    `register`-only additions (non-empty message) and without blaming pre-existing tricks."""
    net, agent = _rom_net(tmp_path, monkeypatch)
    clean_src = "s32 fn_a(s32 x) {\n    return x + 1;\n}\n"
    trick_src = "s32 fn_b(s32 x) {\n    x = x;\n    return x + 1;\n}\n"
    assert net.compile_and_diff(agent, "fn_a", clean_src, "rom").startswith("✅ MATCH")
    assert net.compile_and_diff(agent, "fn_b", trick_src, "rom").startswith("✅ MATCH")

    polisher, _ = net.local_agent("claude-polish-1")
    with net.store.tx() as db:
        db.execute("UPDATE functions SET boost=1 WHERE name='fn_b'")
    brief_trick = net.readability.claim(polisher, "rom")
    assert "tricks that steer the compiler" in brief_trick and "a self-assignment" in brief_trick

    # Adding ONLY `register` while keeping pre-existing `x = x;`: refusal names ONLY `register`
    reg_rewrite = "s32 fn_b(s32 val) {\n    register s32 r = val;\n    val = val;\n    return r + 1;\n}\n"
    with pytest.raises(NetworkError) as exc:
        net.readability.submit(polisher, "rom", "fn_b", reg_rewrite)
    msg = str(exc.value)
    assert "adds a trick" in msg and "`register` on a local" in msg and "self-assignment" not in msg

    # Removing the trick succeeds
    assert net.readability.submit(polisher, "rom", "fn_b",
                                  "/* adds one */\ns32 fn_b(s32 val) {\n    return val + 1;\n}\n").startswith("✅")

    # Clean function: brief has no tricks section, and adding `volatile` or `register` is refused
    brief_clean = net.readability.claim(polisher, "rom")
    assert "tricks that steer" not in brief_clean
    with pytest.raises(NetworkError, match="`register` on a local"):
        net.readability.submit(polisher, "rom", "fn_a",
                               "s32 fn_a(s32 val) {\n    register s32 r = val;\n    return r + 1;\n}\n")
    with pytest.raises(NetworkError, match="`volatile` on a local"):
        net.readability.submit(polisher, "rom", "fn_a",
                               "s32 fn_a(s32 val) {\n    volatile s32 r = val;\n    return r + 1;\n}\n")


def _fork_rig(tmp_path, monkeypatch, source_text: str, *, work_matched: bool = True):
    """A minimal compiler-free ForkEngine project for testing _current_source, _attempt, and _edit_source."""
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    root = tmp_path / "ws" / "proj"
    (root / "src").mkdir(parents=True)
    (root / "build").mkdir()
    (root / "expected").mkdir()
    src_path = root / "src" / "unit.c"
    src_path.write_text(source_text, encoding="utf-8")
    (root / "build" / "unit.o").write_bytes(b"o")
    (root / "expected" / "unit.o").write_bytes(b"o")
    (root / "objdiff.json").write_text(json.dumps({"units": [{
        "name": "unit", "base_path": "build/unit.o", "target_path": "expected/unit.o",
        "metadata": {"source_path": "src/unit.c"},
    }]}))
    net.forks._register("proj", "Proj", "fork", root,
                        {"kind": "fork", "platform": "pc", "origin": "scratch", "ready": True}, "x")
    with net.store.tx() as db:
        pid = db.execute("SELECT id FROM projects WHERE slug='proj'").fetchone()["id"]
        db.execute("INSERT INTO functions(project_id,name,size,n_insns,status,unit,meta) VALUES(?,?,?,?,?,?,?)",
                   (pid, "work", 32, 8, "matched" if work_matched else "open", "unit",
                    json.dumps({"symbol": "work"})))
        db.execute("INSERT INTO functions(project_id,name,size,n_insns,status,unit,meta) VALUES(?,?,?,?,?,?,?)",
                   (pid, "other", 32, 8, "open", "unit", json.dumps({"symbol": "other"})))
    scores = {"work": 100.0 if work_matched else 50.0, "other": 50.0}
    monkeypatch.setattr(net.forks, "_baseline", lambda proj, fp, u, txt: (dict(scores), True))
    monkeypatch.setattr(net.forks, "_build_unit", lambda proj, fp, u: (True, ""))
    monkeypatch.setattr(net.forks, "_commit", lambda *a, **k: None)
    monkeypatch.setattr(net.forks, "_commit_paths", lambda *a, **k: None)
    monkeypatch.setattr(net.forks, "_left_out", lambda *a, **k: False)
    monkeypatch.setattr(ForkProject, "save", lambda self, paths: self)
    monkeypatch.setattr(ForkProject, "take", lambda self, rel: None)
    monkeypatch.setattr(ForkProject, "diff", lambda self, unit, sym: SimpleNamespace(
        match_percent=100.0, matched=True, unit_scores={"work": 100.0, "other": 100.0},
        literals=[], rows=[], order=[], ops={}, renamed=[], render=lambda: ""))
    agent, _ = net.local_agent("claude-fork-1")
    return net, ForkProject(root), src_path, agent


def test_fork_current_source_and_attempt_use_visible_span_past_parked_draft(tmp_path, monkeypatch):
    """A parked `#if 0` draft with `volatile` before the clean matched `#else` definition must not fool
    `_current_source` or `_attempt`'s `was_matched` guard into allowing a `volatile` rewrite."""
    parked_and_matched = (
        "#if 0\n"
        "int work(int x) {\n    volatile int v = x;\n    return v + 1;\n}\n"
        "#else\n"
        "int work(int x) {\n    return x + 1;\n}\n"
        "#endif\n"
        "int other(int y) {\n    return y + 2;\n}\n"
    )
    net, fp, src_path, agent = _fork_rig(tmp_path, monkeypatch, parked_and_matched, work_matched=True)
    fn = net._function("work", "proj")
    cur = net.forks._current_source(fp, fn)
    assert cur is not None and "volatile" not in cur and "return x + 1;" in cur

    # Rewriting matched `work` with `volatile` must be refused despite the parked `#if 0` draft having `volatile`
    with pytest.raises(NetworkError) as exc:
        net.forks._attempt(agent, "proj", "work", "int work(int x) {\n    volatile int v = x;\n    return v + 1;\n}\n")
    assert "`volatile` on a local" in str(exc.value)
    assert src_path.read_text(encoding="utf-8") == parked_and_matched

    # Adding ONLY `register` to matched `work` must be refused with a non-empty `register` finding
    with pytest.raises(NetworkError) as exc_reg:
        net.forks._attempt(agent, "proj", "work", "int work(int x) {\n    register int r = x;\n    return r + 1;\n}\n")
    assert "`register` on a local" in str(exc_reg.value)
    assert src_path.read_text(encoding="utf-8") == parked_and_matched

    # Only a parked draft (no visible definition): `_current_source` returns None rather than the hidden draft
    src_path.write_text("#if 0\nint work(int x) {\n    volatile int v = x;\n    return v + 1;\n}\n#endif\n",
                        encoding="utf-8")
    assert net.forks._current_source(fp, fn) is None


def test_fork_first_match_with_trick_is_committed_and_noted(tmp_path, monkeypatch):
    """Compiler-free check: an unmatched fork function matching with a trick is committed and gets FORK_AGAIN."""
    source = "int work(int x) {\n    return x;\n}\n"
    net, _, _, agent = _fork_rig(tmp_path, monkeypatch, source, work_matched=False)
    trick = "int work(int x) {\n    x = x;\n    return x + 1;\n}\n"
    res = net.forks._attempt(agent, "proj", "work", trick)
    assert res["matched"] is True and res["text"].startswith("✅ MATCH!")
    assert "a self-assignment" in res["text"] and "compile_and_diff" in res["text"]


def test_fork_edit_source_refuses_adding_tricks_to_matched_functions_and_allows_clean_edits(tmp_path, monkeypatch):
    """`edit_file` on a unit source cannot sneak a fakematch trick (or `register`) into an already-matched function,
    even past a parked `#if 0` draft; clean edits to matched functions and edits to open functions still pass."""
    text = (
        "#if 0\n"
        "int work(int x) {\n    volatile int v = x;\n    return v + 1;\n}\n"
        "#else\n"
        "int work(int x) {\n    return x + 1;\n}\n"
        "#endif\n"
        "int other(int y) {\n    return y + 2;\n}\n"
    )
    net, _, src_path, agent = _fork_rig(tmp_path, monkeypatch, text, work_matched=True)

    # Adding `volatile` to the matched `#else` body is refused and leaves the file untouched
    with pytest.raises(NetworkError) as exc:
        net.forks.edit_file(agent, "proj", "src/unit.c",
                            "int work(int x) {\n    return x + 1;\n}",
                            "int work(int x) {\n    volatile int t = x;\n    return t + 1;\n}")
    assert "`volatile` on a local" in str(exc.value)
    assert src_path.read_text(encoding="utf-8") == text

    # Adding `register` to matched `work` is also refused with a non-empty message
    with pytest.raises(NetworkError) as exc_reg:
        net.forks.edit_file(agent, "proj", "src/unit.c",
                            "int work(int x) {\n    return x + 1;\n}",
                            "int work(int x) {\n    register int r = x;\n    return r + 1;\n}")
    assert "`register` on a local" in str(exc_reg.value)
    assert src_path.read_text(encoding="utf-8") == text

    # Clean edit to matched `work` (renaming local/parameter) is allowed
    out = net.forks.edit_file(agent, "proj", "src/unit.c",
                              "int work(int x) {\n    return x + 1;\n}",
                              "int work(int val) {\n    return val + 1;\n}")
    assert out.startswith("✅") and "return val + 1;" in src_path.read_text(encoding="utf-8")

    # Editing an OPEN function (`other`) is not blocked by the matched-function guard
    out_open = net.forks.edit_file(agent, "proj", "src/unit.c",
                                   "int other(int y) {\n    return y + 2;\n}",
                                   "int other(int y) {\n    y = y;\n    return y + 2;\n}")
    assert out_open.startswith("✅") and "y = y;" in src_path.read_text(encoding="utf-8")

    # Adding `extern volatile u32 REG;` inside matched `work` is allowed (external hardware register, not a local)
    out_ext = net.forks.edit_file(agent, "proj", "src/unit.c",
                                  "int work(int val) {\n    return val + 1;\n}",
                                  "int work(int val) {\n    extern volatile u32 REG;\n    return val + (int)REG;\n}")
    assert out_ext.startswith("✅") and "extern volatile u32 REG;" in src_path.read_text(encoding="utf-8")

    # Flipping `#if 0` -> `#if 1` to expose a parked volatile draft as the visible definition is refused
    before_flip = src_path.read_text(encoding="utf-8")
    with pytest.raises(NetworkError, match="`volatile` on a local"):
        net.forks.edit_file(agent, "proj", "src/unit.c", "#if 0", "#if 1")
    assert src_path.read_text(encoding="utf-8") == before_flip


def test_fork_edit_source_allows_splitting_existing_volatile_and_refuses_same_line_additions(tmp_path, monkeypatch):
    """Per-declarator / per-occurrence counting in `edit_file`: splitting `volatile int x, y;` across two lines
    passes, while turning `x = x;` into `x = x; x = x; x = x;` on the same line is refused."""
    text = "int work(int a) {\n    volatile int x, y;\n    x = a;\n    y = x;\n    a = a;\n    return y;\n}\n"
    net, _, src_path, agent = _fork_rig(tmp_path, monkeypatch, text, work_matched=True)
    out = net.forks.edit_file(agent, "proj", "src/unit.c",
                              "    volatile int x, y;",
                              "    volatile int x;\n    volatile int y;")
    assert out.startswith("✅")
    after_split = src_path.read_text(encoding="utf-8")
    with pytest.raises(NetworkError, match="self-assignment"):
        net.forks.edit_file(agent, "proj", "src/unit.c", "    a = a;", "    a = a; a = a; a = a;")
    assert src_path.read_text(encoding="utf-8") == after_split


def test_fork_edit_source_guard_is_fast_on_large_files(tmp_path, monkeypatch):
    """Single-pass indexing in `_check_edit_tricks` stays fast even on a 300-function (~230 KB) matched unit
    while still catching tricks added to any matched function."""
    import time

    fns = []
    for i in range(300):
        lines = [f"int fn_{i:04d}(int a, int b) {{", "    int sum = a + b;"]
        for j in range(18):
            lines.append(f"    sum += (a ^ {j}) + (b & {j + 1}); // step {j}")
        lines.append("    return sum;\n}\n")
        fns.append("\n".join(lines))
    big = "\n".join(fns)
    net, fp, src_path, agent = _fork_rig(tmp_path, monkeypatch, big, work_matched=True)
    scores = {f"fn_{i:04d}": 100.0 for i in range(300)}
    with net.store.tx() as db:
        pid = db.execute("SELECT id FROM projects WHERE slug='proj'").fetchone()["id"]
        db.execute("DELETE FROM functions WHERE project_id=?", (pid,))
        db.executemany(
            "INSERT INTO functions(project_id,name,size,n_insns,status,unit,meta) VALUES(?,?,?,?,?,?,?)",
            [(pid, f"fn_{i:04d}", 64, 16, "matched", "unit", json.dumps({"symbol": f"fn_{i:04d}"}))
             for i in range(300)],
        )
    monkeypatch.setattr(net.forks, "_baseline", lambda proj, f, u, txt: (dict(scores), True))
    monkeypatch.setattr(ForkProject, "diff", lambda self, unit, sym: SimpleNamespace(
        match_percent=100.0, matched=True, unit_scores=dict(scores),
        literals=[], rows=[], order=[], ops={}, renamed=[], render=lambda: ""))

    t0 = time.perf_counter()
    out = net.forks.edit_file(agent, "proj", "src/unit.c",
                              "int fn_0150(int a, int b) {\n    int sum = a + b;",
                              "int fn_0150(int a, int b) {\n    int sum = b + a;")
    elapsed = time.perf_counter() - t0
    assert out.startswith("✅") and elapsed < 2.0

    t1 = time.perf_counter()
    with pytest.raises(NetworkError, match="`volatile` on a local"):
        net.forks.edit_file(agent, "proj", "src/unit.c",
                            "int fn_0299(int a, int b) {\n    int sum = a + b;",
                            "int fn_0299(int a, int b) {\n    volatile int sum = a + b;")
    assert time.perf_counter() - t1 < 2.0


def test_simple_permuter_only_removes_register_and_never_adds_tricks():
    """`permuter._toggle_register` removes an existing `register` but never adds one for `permute.py` to discard."""
    clean = "s32 f(s32 a) {\n    s32 b = a + 1;\n    s32 c = b;\n    return c * 2;\n}\n"
    with_reg = "s32 f(s32 a) {\n    register s32 b = a + 1;\n    return b * 2;\n}\n"
    assert permuter._toggle_register(clean.split("\n"), random.Random(0)) is None
    stripped = permuter._toggle_register(with_reg.split("\n"), random.Random(0))
    assert stripped is not None and "\n".join(stripped) == "s32 f(s32 a) {\n    s32 b = a + 1;\n    return b * 2;\n}\n"
    for seed in range(200):
        cand = permuter.mutate(clean, random.Random(seed))
        if cand is not None:
            assert not fakematch.added(clean, cand), (seed, cand)


def test_deep_permuter_skips_trick_adding_variants(tmp_path, monkeypatch):
    """`deep_permuter.Search` inherits `Permuter._permute`, so it also skips variants that add a trick or `register`."""
    net = RomNetwork(tmp_path / "app.db", tmp_path / "ws")
    with net.store.tx() as db:
        pid = db.execute("INSERT INTO projects(slug,name,description,arch,big_endian,root,config) VALUES(?,?,?,?,?,?,?)",
                         ("g", "G", "", "mips", 1, str(tmp_path), json.dumps({"kind": "rom"}))).lastrowid
        db.execute("INSERT INTO context_versions(project_id, version, header, message, created_at) VALUES(?,1,'','s',0)",
                   (pid,))
        start = "s32 f(s32 a) {\n    s32 b = a + 1;\n    return b * 2;\n}\n"
        db.execute("INSERT INTO functions(project_id,name,size,n_insns,status,unit,best_score,best_source) "
                   "VALUES(?,?,?,?,?,?,?,?)", (pid, "f", 32, 8, "open", "u", 50, start))
    fn = net._function("f", "g")
    proj = net.project_row("g")
    agent, _ = net.local_agent("deep-permuter")

    trick_vol = start.replace("s32 b = a + 1;", "volatile s32 b = a + 1;")
    trick_reg = start.replace("s32 b = a + 1;", "register s32 b = a + 1;")
    clean = start.replace("return b * 2;", "return (b * 2);")

    class FakeGen:
        def __init__(self):
            self.sent = False

        def batch(self, job):
            if self.sent:
                return []
            self.sent = True
            return [trick_vol, trick_reg, clean]

        def close(self):
            pass

    monkeypatch.setattr(permute, "available", lambda: True)
    monkeypatch.setattr(permute, "Generator", FakeGen)
    search = deep_permuter.Search(net, 1, 10, SimpleNamespace(check_cancel=lambda: None, progress=lambda *_: None))
    judged = []
    monkeypatch.setattr(search, "_score", lambda ag, pr, f, cand, best, fork: judged.append(cand) or 0)
    st = permute.State()
    search._permute(agent, proj, fn, st)
    assert judged == [clean] and (st.variants, st.matched) == (1, 1)


@pytest.fixture
def rom(built, tmp_path):  # noqa: F811
    net = RomNetwork(tmp_path / "decomp.db", tmp_path)
    slug = net.import_rom(ROM, confirmed=True, log=lambda *_: None)
    agent, _ = net.local_agent("claude-opus-5.5-1")
    net.split_function(agent, slug, "func_800007C4", "0x800007D0")
    return net, slug, agent


def test_a_match_through_a_trick_is_saved_and_named(rom):
    """The judge decides the bytes, so the match is kept; the helper is told what its C hides and to note it."""
    net, slug, agent = rom
    trick = CLAMP.replace("    return v;", "    v = v;\n    return v;")
    text = net.compile_and_diff(agent, "func_800007D0", trick, slug)
    assert text.startswith("✅ MATCH") and "a self-assignment" in text and "add_note" in text
    assert "make_readable" not in text
    assert net._function("func_800007D0", slug)["status"] == "matched"
    brief = net.readability.claim(agent, slug)
    assert "tricks that steer the compiler" in brief and "a self-assignment" in brief
    assert net.readability.submit(agent, slug, "func_800007D0", CLAMP).startswith("✅")  # the real form still matches


def test_polishing_refuses_a_rewrite_that_adds_a_trick(rom):
    net, slug, agent = rom
    assert net.compile_and_diff(agent, "func_800007D0", CLAMP, slug).startswith("✅ MATCH")
    assert "tricks that steer" not in net.readability.claim(agent, slug)
    trick = CLAMP.replace("    return v;", "    volatile s32 kept = v;\n    return kept;")
    with pytest.raises(NetworkError, match="adds a trick"):
        net.readability.submit(agent, slug, "func_800007D0", trick)
