"""Fakematches: C that reaches the game's bytes through a trick that steers the compiler, not through what the
original programmer wrote. A `volatile` local, an empty block, `do { } while (0)` in a function body, `x = x;`,
`+ 0`: each one moves a load, a register or a branch, and each one hides the real source behind it (usually a missing
helper or macro, a wrong type, or two variables merged into one). The judge still decides the bytes; this says
whether the C that made them can be read as the game's own source (guide("rules")).

The checks are deliberately narrow, so genuine original code passes them: `volatile` through a pointer or reference
(hardware registers, data an interrupt handler shares), an empty loop body (`while (*s++) ;`), `case X: ;`,
`for (;;)`, `do { } while (0)` inside a macro's definition or with a `break` (single-exit cleanup), parallel array
subscripts (`m[i * 4 + 0]`, `a[i * 1]`), `sizeof(...) * 1`, and empty aggregate initialisers (`{ {}, {} }`). What no
pattern can see (a dummy local that only burns a register, a temporary with no meaning) is the guide's to teach.

Used where a match is announced (network.py, app/forkengine.py), when guarding matched functions against rewrites or
edits that add tricks (app/forkengine.py, app/readable.py), in the polishing brief (app/readable.py), and by the
permuter (app/permute.py), whose rewrites may add such tricks: a variant that adds one isn't judged.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from .forks.csource import _blank, _condition

SHOWN = 6  # findings listed in one note; the rest are counted


@dataclass(frozen=True)
class Finding:
    line: int  # 1-based, in the source given
    what: str  # the pattern, in a few words
    hides: str  # what it usually stands for: where to look for the real source


VOLATILE = ("`volatile` on a local", "a wrong type, an aliasing pointer or a missing call")
DO_WHILE_0 = ("`do { } while (0)` in a function body", "a macro the original called")
CONSTANT_IF = ("`if (0)` / `if (1)`", "a sequence point, a type width or a missing inline helper")
EMPTY_IF = ("an empty `if` or `else`", "a removed debug call, or a condition the original wrote differently")
EMPTY_BLOCK = ("an empty `{ }` block", "a scoped local, a macro's expansion or a removed debug call")
BARE_SEMICOLON = ("a bare `;` statement", "a macro's expansion or a removed debug call")
SELF_ASSIGN = ("a self-assignment `x = x;`", "a sequence point, a type width or a missing helper")
PLUS_ZERO = ("`+ 0`", "a type width, a struct member or a missing helper")
TIMES_ONE = ("`* 1`", "a type width, an array stride or a missing helper")
ASM = ("inline assembly", "C the original wrote: a match must come from C")
REGISTER = ("`register` on a local", "a different declaration order or type")

_PREPROCESSOR = re.compile(r"^[ \t]*#(?:[^\n]*\\\r?\n)*[^\n]*", re.M)
_DO_WHILE_0 = re.compile(r"\}\s*while\s*\(\s*0\s*\)")
_CONSTANT_IF = re.compile(r"\bif\s*\(\s*[01]\s*\)")
_IF = re.compile(r"\bif\s*\(")
_ELSE_EMPTY = re.compile(r"\belse\s*(?:\{\s*\}|;)")
_EMPTY_BLOCK = re.compile(r"\{\s*\}")
# `x = x;`, `s->x = s->x;`, `a[i] = a[i];`, where a statement starts (_is_statement_start checks what comes before it)
_SELF_ASSIGN = re.compile(r"([A-Za-z_]\w*(?:\s*(?:->|\.)\s*[A-Za-z_]\w*|\s*\[[^\]\[;]*\])*)\s*=\s*\1\s*;")
_PLUS_ZERO = re.compile(r"(?<=[\w)\]])\s*\+\s*0(?![\w.])")
_TIMES_ONE = re.compile(r"(?<=[\w)\]])\s*\*\s*1(?![\w.])")
_UNARY_PREFIX = re.compile(r"\b(?:return|case)\s*$")
_FLOAT_EXP = re.compile(r"(?:\b\d+(?:\.\d*)?|\.\d+)[eE]$|\b0[xX][0-9a-fA-F]+(?:\.[0-9a-fA-F]*)?[pP]$")
_SIZEOF_IDENT = re.compile(r"\bsizeof\s+[A-Za-z_]\w*\s*$")
_SIZEOF_CALL = re.compile(r"\bsizeof\s*$")
_ASM = re.compile(r"\b(?:asm|_asm|__asm|__asm__)\b")
# `register u32 x asm("r4")`, `asm("$a0")`, MIPS's numeric `asm("$4")` and `asm("$zero")`: a register variable,
# genuine where the project uses them (guide("fork")); app/forkengine.py's inline-assembly check uses the same pattern
REGISTER_VARIABLE = re.compile(
    r"\b(?:asm|__asm__|__asm)\s*\(\s*\"\$?(?:zero|[a-z]{1,2}\d{0,2}|3[01]|[12]?\d)\"\s*\)", re.I)
# `register` itself is genuine where a codebase uses it (IDO, GCC at -O0), so a match isn't told about it; a rewrite
# that adds one (decomp-permuter's do) steers allocation, and `added` / `added_findings` count it
_REGISTER = re.compile(r"\bregister\b")
_CONDITIONAL = re.compile(r"^[ \t]*#[ \t]*(if|ifdef|ifndef|elif|else|endif)\b(.*)$")
_WRAPPER = re.compile(r"(?:\bextern|\bnamespace(?:\s+[A-Za-z_]\w*(?:\s*::\s*[A-Za-z_]\w*)*)?)\s*$")
_FUNC_QUAL = re.compile(r"(?:\b(?:const|volatile|noexcept|override|final)|&&?)\s*$")
_PAREN_QUAL = re.compile(r"\b(?:noexcept|throw)\s*$")
_VOLATILE = re.compile(r"\bvolatile\b")
_BLOCK_KW = re.compile(r"\b(do|else|try)\s*$")
_PAREN_BLOCK_KW = re.compile(r"\b(if|while|for|switch|catch)\s*$")
_STMT_KW = re.compile(r"\b(?:else|do)\s*$")
_PAREN_STMT_KW = re.compile(r"\b(?:if|while|for|switch)\s*$")
_BREAK = re.compile(r"\bbreak\b")
_BREAK_TARGET = frozenset({"for", "while", "do", "switch"})


def _one_branch(clean: str) -> str:
    """`clean` with one branch of each conditional kept and the others blanked: the first branch that isn't provably
    false (`csource._condition`, assuming no macro values). Code the compiler never sees can't steer it, and braces
    counted in both branches of an `#ifdef` / `#else` would lose track of where a function ends."""
    lines = clean.split("\n")
    stack: list[list[bool]] = []  # per open conditional: [this branch is kept, a branch was kept already]
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _CONDITIONAL.match(line)
        if m:
            kind, cond = m[1], m[2]
            j = i
            while cond.rstrip("\r").endswith("\\") and j + 1 < len(lines):
                j += 1
                cond = cond.rstrip("\r")[:-1] + " " + lines[j]
            if kind in ("if", "ifdef", "ifndef"):
                keep = _condition(cond, set()) is not False if kind == "if" else True
                stack.append([keep, keep])
            elif kind == "elif" and stack:
                keep = (not stack[-1][1]) and (_condition(cond, set()) is not False)
                stack[-1] = [keep, stack[-1][1] or keep]
            elif kind == "else" and stack:
                keep = not stack[-1][1]
                stack[-1] = [keep, True]
            elif kind == "endif" and stack:
                stack.pop()
            i = j + 1
            continue
        if not all(keep for keep, _ in stack):
            lines[i] = " " * len(line)
        i += 1
    return "\n".join(lines)


def _without_preprocessor(clean: str) -> str:
    """`clean` with one branch of each conditional, and every preprocessor line (and its continuations) blanked: a
    macro's own `do { } while (0)` is the idiom, not a trick."""
    return _PREPROCESSOR.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), _one_branch(clean))


def _open_paren(text: str, close_at: int) -> int:
    """The index of the `(` that matches the `)` at `close_at`, or -1 when unmatched."""
    depth = 0
    for i in range(close_at, -1, -1):
        depth += (text[i] == ")") - (text[i] == "(")
        if depth == 0:
            return i
    return -1


def _close_paren(text: str, at: int) -> int:
    """The index just past the `)` that closes the `(` at `at` (len(text) when it isn't closed)."""
    depth = 0
    for i in range(at, len(text)):
        depth += (text[i] == "(") - (text[i] == ")")
        if depth == 0:
            return i + 1
    return len(text)


def _strip_qualifiers(before: str) -> str:
    """Strip chained C++ function qualifiers (`const`, `volatile`, `noexcept(...)`, `throw(...)`, `override`,
    `final`, `&`/`&&`) from the end of a header before `{`."""
    while True:
        if (m := _FUNC_QUAL.search(before)):
            before = before[:m.start()].rstrip()
            continue
        if before.endswith(")"):
            open_at = _open_paren(before, len(before) - 1)
            if open_at >= 0 and _PAREN_QUAL.search(before[:open_at]):
                before = _PAREN_QUAL.sub("", before[:open_at]).rstrip()
                continue
        return before


def _bodies(clean: str) -> list[tuple[int, int]]:
    """(start, end) of each function body's inside: a `{` right after a parameter list's `)` (with optional C++
    qualifiers) or after K&R parameter declarations' `;`, at file scope or inside `extern "C" { }` and namespaces.
    Struct, union and enum bodies and initialisers aren't bodies."""
    spans, stack = [], []  # per open brace: ("wrap", _) extern "C" or a namespace, ("body", start), or ("other", _)
    for i, c in enumerate(clean):
        if c == "{":
            if stack and stack[-1][0] != "wrap":
                stack.append(("other", 0))
                continue
            before = clean[:i].rstrip()
            if _WRAPPER.search(before):  # (`extern "C"`'s string is blanked: `extern` is what's left)
                stack.append(("wrap", 0))
                continue
            before = _strip_qualifiers(before)
            stack.append(("body", i + 1) if before.endswith((")", ";")) else ("other", 0))
        elif c == "}" and stack:
            kind, start = stack.pop()
            if kind == "body":
                spans.append((start, i))
    return spans


def _prev(text: str, at: int) -> str:
    """The last character before `at` that isn't white space ("" at the start)."""
    before = text[:at].rstrip()
    return before[-1] if before else ""


def _in_parens(body: str) -> list[int]:
    """For each position of `body`, how deep it is inside parentheses (a `for (;;)` header's `;` aren't statements)."""
    depth, out = 0, []
    for c in body:
        if c == ")":
            depth = max(0, depth - 1)
        out.append(depth)
        if c == "(":
            depth += 1
    return out


def _in_brackets(body: str) -> list[int]:
    """For each position of `body`, how deep it is inside `[...]` (parallel subscripts like `m[i * 4 + 0]`)."""
    depth, out = 0, []
    for c in body:
        if c == "]":
            depth = max(0, depth - 1)
        out.append(depth)
        if c == "[":
            depth += 1
    return out


def _brace_info(body: str) -> tuple[list[bool], dict[int, str], dict[int, tuple[int, str]]]:
    """Classify every `{`/`}` in `body` so empty aggregate initialisers (`{ {}, {} }`), local struct definitions and
    single-exit `do { ... break; } while (0)` blocks aren't mistaken for tricks."""
    stack: list[tuple[int, str, bool]] = []
    in_block: list[bool] = []
    open_owner: dict[int, str] = {}
    close_to_open: dict[int, tuple[int, str]] = {}
    for i, c in enumerate(body):
        parent_block = stack[-1][2] if stack else True
        if c == "{":
            in_block.append(parent_block)
            if not parent_block:
                owner, is_block = "nonblock", False
            else:
                before = body[:i].rstrip()
                if before == "" or before.endswith((";", "{", "}", ":")):
                    owner, is_block = "block", True
                elif (m := _BLOCK_KW.search(before)):
                    owner, is_block = m.group(1), True
                elif before.endswith(")"):
                    open_at = _open_paren(before, len(before) - 1)
                    if open_at >= 0 and (m := _PAREN_BLOCK_KW.search(before[:open_at])):
                        owner, is_block = m.group(1), True
                    else:
                        owner, is_block = "nonblock", False
                else:
                    owner, is_block = "nonblock", False
            open_owner[i] = owner
            stack.append((i, owner, is_block))
        elif c == "}":
            if stack:
                open_idx, owner, _ = stack.pop()
                close_to_open[i] = (open_idx, owner)
            in_block.append(stack[-1][2] if stack else True)
        else:
            in_block.append(parent_block)
    return in_block, open_owner, close_to_open


def _has_direct_break(body: str, open_idx: int, close_idx: int, open_owner: dict[int, str]) -> bool:
    """True when a `break` inside `body[open_idx + 1:close_idx]` exits this `do { ... } while (0)` rather than a
    nested loop or switch."""
    inner = body[open_idx + 1:close_idx]
    if not _BREAK.search(inner):
        return False
    breaks = {open_idx + 1 + m.start() for m in _BREAK.finditer(inner)}
    nested = 0
    stack: list[bool] = []
    for i in range(open_idx + 1, close_idx):
        c = body[i]
        if c == "{":
            target = open_owner.get(i) in _BREAK_TARGET
            stack.append(target)
            if target:
                nested += 1
        elif c == "}" and stack:
            if stack.pop():
                nested -= 1
        elif i in breaks and nested == 0:
            return True
    return False


def _is_statement_start(body: str, pos: int) -> bool:
    """True when `pos` begins a statement of its own. A `)` only starts a statement when closing an `if`/`while`/
    `for`/`switch` condition, never a pointer cast like `*(void **)p = p;`."""
    before = body[:pos].rstrip()
    if before == "" or before.endswith((";", "{", "}", ":")):
        return True
    if _STMT_KW.search(before):
        return True
    if before.endswith(")"):
        open_at = _open_paren(before, len(before) - 1)
        return open_at >= 0 and bool(_PAREN_STMT_KW.search(before[:open_at]))
    return False


def _is_sizeof(body: str, pos: int) -> bool:
    """True when the operand right before `* 1` at `pos` is a `sizeof(...)` / `sizeof x` expression."""
    before = body[:pos].rstrip()
    if _SIZEOF_IDENT.search(before):
        return True
    if before.endswith(")"):
        open_at = _open_paren(before, len(before) - 1)
        return open_at >= 0 and bool(_SIZEOF_CALL.search(before[:open_at]))
    return False


def _scan(body: str) -> list[tuple[int, tuple[str, str]]]:
    """(offset in `body`, kind) of each finding in one function body (comments, strings and preprocessor lines
    blanked)."""
    found = []
    in_block, open_owner, close_to_open = _brace_info(body)
    for m in _VOLATILE.finditer(body):
        if not in_block[m.start()]:
            continue
        # `volatile u32 *reg`, `volatile int &x`, `(volatile u8 *)0x...`: pointer, reference or cast, genuine uses
        rest = re.match(r"[^;=,)>]*", body[m.end():]).group()
        follows = body[m.end() + len(rest):m.end() + len(rest) + 1]
        if "*" not in rest and "&" not in rest and follows not in (")", ">"):
            found.append((m.start(), VOLATILE))
    for m in _DO_WHILE_0.finditer(body):
        pair = close_to_open.get(m.start())
        # `do { if (!a) break; g(); } while (0);` is structured single-exit cleanup, not a compiler-steering trick
        if pair is not None and pair[1] == "do" and not _has_direct_break(body, pair[0], m.start(), open_owner):
            found.append((m.start(), DO_WHILE_0))
    found += [(m.start(), CONSTANT_IF) for m in _CONSTANT_IF.finditer(body)]
    for m in _IF.finditer(body):
        after = body[_close_paren(body, m.end() - 1):]
        if re.match(r"\s*(?:\{\s*\}|;)", after):
            found.append((m.start(), EMPTY_IF))
    found += [(m.start(), EMPTY_IF) for m in _ELSE_EMPTY.finditer(body)]
    for m in _EMPTY_BLOCK.finditer(body):
        # a statement of its own (including right after the function's `{`), never an aggregate initialiser `{ {}, {} }`
        if in_block[m.start()] and _prev(body, m.start()) in ("", ";", "{", "}"):
            found.append((m.start(), EMPTY_BLOCK))
    depth = _in_parens(body)
    brackets = _in_brackets(body)
    for i, c in enumerate(body):
        # `; ;` or `{ ;` (including right after the function's `{`), outside a for header; `case X: ;`, `label: ;`
        # and `while (...) ;` are the language's own
        if c == ";" and depth[i] == 0 and in_block[i] and _prev(body, i) in ("", ";", "{"):
            found.append((i, BARE_SEMICOLON))
    found += [(m.start(1), SELF_ASSIGN) for m in _SELF_ASSIGN.finditer(body)
              if depth[m.start(1)] == 0 and _is_statement_start(body, m.start(1))]
    found += [(m.start(), PLUS_ZERO) for m in _PLUS_ZERO.finditer(body)
              if brackets[m.start()] == 0 and not _UNARY_PREFIX.search(body[:m.start()])
              and not _FLOAT_EXP.search(body[:m.start()])]
    found += [(m.start(), TIMES_ONE) for m in _TIMES_ONE.finditer(body)
              if brackets[m.start()] == 0 and not _is_sizeof(body, m.start())]
    found += [(m.start(), ASM) for m in _ASM.finditer(body)]
    return found


def findings(source: str) -> list[Finding]:
    """The fakematch patterns in the function bodies of `source`, in order. Declarations, macros' definitions and
    data around them aren't looked at."""
    clean = _without_preprocessor(_blank(source))
    out = []
    for start, end in _bodies(clean):
        body = clean[start:end]
        for at, (what, hides) in _scan(body):
            if (what, hides) == ASM and REGISTER_VARIABLE.match(source, start + at):
                continue
            out.append(Finding(source.count("\n", 0, start + at) + 1, what, hides))
    return sorted(set(out), key=lambda f: (f.line, f.what))


def _register_findings(source: str) -> list[Finding]:
    """Each `register` keyword in a function body of `source` (one per occurrence, for counting in `added`)."""
    clean = _without_preprocessor(_blank(source))
    return [
        Finding(source.count("\n", 0, start + m.start()) + 1, REGISTER[0], REGISTER[1])
        for start, end in _bodies(clean)
        for m in _REGISTER.finditer(clean[start:end])
    ]


def _steering(source: str) -> Counter:
    """How many of each trick `source` has, for `added`: its findings, and `register` in its function bodies."""
    counts = Counter(f.what for f in findings(source))
    counts[REGISTER[0]] = len(_register_findings(source))
    return counts


def added(base: str, variant: str) -> bool:
    """True when `variant` has a fakematch pattern `base` didn't have (more of one kind counts), or more `register`
    locals: a rewrite that steers the compiler with a trick rather than one that reads like the original."""
    had, has = _steering(base), _steering(variant)
    return any(n > had[what] for what, n in has.items())


def added_findings(base: str, variant: str) -> list[Finding]:
    """Only the tricks in `variant` whose count increased over `base` (including `register` locals). Never empty
    when `added(base, variant)` is True, and never blames pre-existing tricks whose count did not increase."""
    base_found, variant_found = findings(base), findings(variant)
    base_regs, variant_regs = _register_findings(base), _register_findings(variant)
    had = Counter(f.what for f in base_found)
    had[REGISTER[0]] = len(base_regs)
    has = Counter(f.what for f in variant_found)
    has[REGISTER[0]] = len(variant_regs)
    increased = {what for what, n in has.items() if n > had[what]}
    if not increased:
        return []
    out = [f for f in variant_found if f.what in increased]
    if REGISTER[0] in increased:
        out += list(set(variant_regs))
    return sorted(out, key=lambda f: (f.line, f.what))


def listing(found: list[Finding]) -> str:
    """The findings as lines for an agent: where, what, and what each usually hides."""
    lines = [f"- line {f.line}: {f.what}: usually {f.hides}" for f in found[:SHOWN]]
    if len(found) > SHOWN:
        lines.append(f"- and {len(found) - SHOWN} more")
    return "\n".join(lines)


def note(source: str, again: str) -> str:
    """What a match's result adds when its C has fakematch patterns ("" when it has none). `again`: how this
    project's agent replaces the matching C with the real form."""
    found = findings(source)
    if not found:
        return ""
    return ("\n\n⚠️ The bytes match, but the C reaches them through a trick that steers the compiler (a fakematch: "
            "guide(\"rules\")). Each one hides what the original programmer wrote:\n" + listing(found) +
            f"\nLook for the real form (a missing helper or macro, a wrong type, two variables merged into one). {again}")
