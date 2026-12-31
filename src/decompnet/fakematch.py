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
_FOR_KW = re.compile(r"\bfor\s*$")
_BREAK = re.compile(r"\bbreak\b")
_CTRL_WORD = re.compile(r"[A-Za-z_]\w*")
_NON_LABEL_KW = frozenset({
    "if", "else", "while", "for", "do", "switch", "break", "case", "default", "return", "goto", "continue", "try",
    "catch",
})
_NON_DECL_START = re.compile(r"^\s*(?:return|goto|delete|throw|case|default)\b")
_EXTERN_OR_TYPEDEF = re.compile(r"\b(?:extern|typedef)\b")
_PTR_REF_OPEN = re.compile(r"[*&(]")
_PAREN_PTR_REF = re.compile(r"\s*\(\s*([*&][^()]*)\)\s*[\[(]")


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


def _has_direct_break(body: str, open_idx: int, close_idx: int) -> bool:
    """True when a `break` inside `body[open_idx + 1:close_idx]` exits this `do { ... } while (0)` rather than a
    nested loop or switch (braced or unbraced)."""
    inner = body[open_idx + 1:close_idx]
    if not _BREAK.search(inner):
        return False
    n = len(inner)
    pos = 0
    # Frames on `stack` are (kind, is_target):
    #   "block": compound `{ ... }`, ended by `}`
    #   "if":    single-statement `if (...)` body, ended by one statement (unless `else` follows)
    #   "else":  single-statement `else` body, ended by one statement
    #   "do":    single-statement inner `do` body, ended by one statement followed by `while (...);`
    #   "loop":  single-statement `while`/`for`/`switch` body, ended by one statement
    stack: list[tuple[str, bool]] = []
    nested = 0

    def skip_ws(i: int) -> int:
        while i < n and inner[i].isspace():
            i += 1
        return i

    def peek_word(i: int) -> tuple[str, int]:
        m = _CTRL_WORD.match(inner, i)
        return (m.group(0), m.end()) if m else ("", i)

    def finish_stmt(i: int) -> int:
        nonlocal nested
        while stack and stack[-1][0] != "block":
            kind, target = stack[-1]
            if kind == "if":
                j = skip_ws(i)
                w, w_end = peek_word(j)
                if w == "else":
                    stack[-1] = ("else", False)
                    return w_end
            stack.pop()
            if target:
                nested -= 1
            if kind == "do":
                j = skip_ws(i)
                w, w_end = peek_word(j)
                if w == "while":
                    j = skip_ws(w_end)
                    if j < n and inner[j] == "(":
                        j = _close_paren(inner, j)
                    j = skip_ws(j)
                    if j < n and inner[j] == ";":
                        j += 1
                    i = j
        return i

    while pos < n:
        pos = skip_ws(pos)
        if pos >= n:
            break
        c = inner[pos]
        if c == "{":
            stack.append(("block", False))
            pos += 1
            continue
        if c == "}":
            while stack:
                kind, target = stack.pop()
                if target:
                    nested -= 1
                if kind == "block":
                    break
            pos = finish_stmt(pos + 1)
            continue
        if c == ";":
            pos = finish_stmt(pos + 1)
            continue
        w, w_end = peek_word(pos)
        if w == "case":
            j, paren, qmark = w_end, 0, 0
            while j < n:
                ch = inner[j]
                if ch == "(":
                    paren += 1
                elif ch == ")":
                    paren = max(0, paren - 1)
                elif ch == "?" and paren == 0:
                    qmark += 1
                elif ch == ":" and paren == 0:
                    if j + 1 < n and inner[j + 1] == ":":
                        j += 2
                        continue
                    if qmark > 0:
                        qmark -= 1
                    else:
                        j += 1
                        break
                elif ch in ";}" and paren == 0:
                    break
                j += 1
            pos = j
            continue
        if w == "default":
            j = skip_ws(w_end)
            if j < n and inner[j] == ":":
                pos = j + 1
                continue
        if w and w not in _NON_LABEL_KW:
            j = skip_ws(w_end)
            if j < n and inner[j] == ":" and (j + 1 >= n or inner[j + 1] != ":"):
                pos = j + 1
                continue
        if w == "break":
            if nested == 0:
                return True
            j = skip_ws(w_end)
            pos = finish_stmt(j + 1 if j < n and inner[j] == ";" else j)
            continue
        if w == "if":
            j = skip_ws(w_end)
            if j < n and inner[j] == "(":
                j = _close_paren(inner, j)
            stack.append(("if", False))
            pos = j
            continue
        if w in ("while", "for", "switch"):
            j = skip_ws(w_end)
            if j < n and inner[j] == "(":
                j = _close_paren(inner, j)
            stack.append(("loop", True))
            nested += 1
            pos = j
            continue
        if w == "do":
            stack.append(("do", True))
            nested += 1
            pos = w_end
            continue
        if w == "else":
            stack.append(("else", False))
            pos = w_end
            continue
        if w == "try":
            pos = w_end
            continue
        if w == "catch":
            j = skip_ws(w_end)
            pos = _close_paren(inner, j) if j < n and inner[j] == "(" else w_end
            continue
        j, p_depth, b_depth = pos, 0, 0
        while j < n:
            ch = inner[j]
            if ch == "(":
                p_depth += 1
            elif ch == ")":
                p_depth = max(0, p_depth - 1)
            elif ch == "{":
                b_depth += 1
            elif ch == "}":
                if b_depth == 0:
                    break
                b_depth -= 1
            elif ch == ";" and p_depth == 0 and b_depth == 0:
                j += 1
                break
            j += 1
        pos = finish_stmt(j if j > pos else pos + 1)
    return False


def _strip_stmt_prefixes(body: str, start: int, limit: int) -> int:
    """Advance `start` (never past `limit`) past any leading `else`, `do`, `case ...:`, `default:` or `label:`."""
    n = len(body)
    pos = start
    while pos < limit:
        while pos < limit and body[pos].isspace():
            pos += 1
        if pos >= limit:
            break
        m = _CTRL_WORD.match(body, pos)
        if not m or m.end() > limit:
            break
        w = m.group(0)
        if w in ("else", "do"):
            pos = m.end()
            continue
        if w == "case":
            j, paren, qmark = m.end(), 0, 0
            colon = -1
            while j < limit:
                ch = body[j]
                if ch == "(":
                    paren += 1
                elif ch == ")":
                    paren = max(0, paren - 1)
                elif ch == "?" and paren == 0:
                    qmark += 1
                elif ch == ":" and paren == 0:
                    if j + 1 < n and body[j + 1] == ":":
                        j += 2
                        continue
                    if qmark > 0:
                        qmark -= 1
                    else:
                        colon = j
                        break
                j += 1
            if colon >= 0:
                pos = colon + 1
                continue
            break
        if w == "default":
            j = m.end()
            while j < limit and body[j].isspace():
                j += 1
            if j < limit and body[j] == ":":
                pos = j + 1
                continue
            break
        if w not in _NON_LABEL_KW:
            j = m.end()
            while j < limit and body[j].isspace():
                j += 1
            if j < limit and body[j] == ":" and (j + 1 >= n or body[j + 1] != ":"):
                pos = j + 1
                continue
        break
    return pos


def _enclosing_decl(body: str, pos: int, depth: list[int],
                    close_to_open: dict[int, tuple[int, str]]) -> tuple[int, int] | None:
    """(start, end) of the `;`-terminated local declaration containing `pos` (at block scope or in a `for (` init
    clause), or None when `pos` is inside a cast, call, prototype parameter list or expression."""
    n = len(body)
    if depth[pos] == 0:
        decl_start, p_depth, b_depth = 0, 0, 0
        i = pos - 1
        while i >= 0:
            c = body[i]
            if c == ")":
                if p_depth == 0 and b_depth == 0:
                    open_at = _open_paren(body, i)
                    if open_at >= 0 and _PAREN_STMT_KW.search(body[:open_at]):
                        decl_start = i + 1
                        break
                p_depth += 1
            elif c == "(":
                p_depth = max(0, p_depth - 1)
            elif c == "]":
                b_depth += 1
            elif c == "[":
                b_depth = max(0, b_depth - 1)
            elif c == "}":
                if p_depth == 0 and b_depth == 0:
                    pair = close_to_open.get(i)
                    if pair is not None and pair[1] == "nonblock":
                        i = pair[0] - 1
                        continue
                    decl_start = i + 1
                    break
            elif p_depth == 0 and b_depth == 0 and c in ";{":
                decl_start = i + 1
                break
            i -= 1
        decl_end, p_depth, b_depth, c_depth = -1, 0, 0, 0
        for j in range(pos, n):
            c = body[j]
            if c == "(":
                p_depth += 1
            elif c == ")":
                p_depth = max(0, p_depth - 1)
            elif c == "[":
                b_depth += 1
            elif c == "]":
                b_depth = max(0, b_depth - 1)
            elif c == "{":
                c_depth += 1
            elif c == "}":
                if c_depth == 0:
                    break
                c_depth -= 1
            elif c == ";" and p_depth == 0 and b_depth == 0 and c_depth == 0:
                decl_end = j
                break
        if decl_end < 0:
            return None
        return _strip_stmt_prefixes(body, decl_start, pos), decl_end
    if depth[pos] == 1:
        p_depth, open_p = 0, -1
        for i in range(pos - 1, -1, -1):
            c = body[i]
            if c == ")":
                p_depth += 1
            elif c == "(":
                if p_depth == 0:
                    open_p = i
                    break
                p_depth -= 1
        if open_p < 0 or not _FOR_KW.search(body[:open_p]) or ";" in body[open_p + 1:pos]:
            return None
        p_depth, b_depth, c_depth = 0, 0, 0
        for j in range(pos, n):
            c = body[j]
            if c == "(":
                p_depth += 1
            elif c == ")":
                if p_depth == 0:
                    return None
                p_depth -= 1
            elif c == "[":
                b_depth += 1
            elif c == "]":
                b_depth = max(0, b_depth - 1)
            elif c == "{":
                c_depth += 1
            elif c == "}":
                c_depth = max(0, c_depth - 1)
            elif c == ";" and p_depth == 0 and b_depth == 0 and c_depth == 0:
                return open_p + 1, j
    return None


def _split_declarators(decl: str) -> list[tuple[int, str]]:
    """Split a declaration on top-level commas (outside `()`, `[]`, `{}`, and template `<...>` before `=`),
    returning `(offset_in_decl, slice)` for each declarator."""
    def split(track_angles: bool) -> tuple[list[tuple[int, str]], int]:
        out: list[tuple[int, str]] = []
        start = p_depth = b_depth = c_depth = a_depth = 0
        in_init = False
        n = len(decl)
        for i, c in enumerate(decl):
            if c == "(":
                p_depth += 1
            elif c == ")":
                p_depth = max(0, p_depth - 1)
            elif c == "[":
                b_depth += 1
            elif c == "]":
                b_depth = max(0, b_depth - 1)
            elif c == "{":
                c_depth += 1
            elif c == "}":
                c_depth = max(0, c_depth - 1)
            elif track_angles and not in_init and p_depth == 0 and b_depth == 0 and c_depth == 0:
                if c == "<" and (i + 1 >= n or decl[i + 1] not in "<="):
                    a_depth += 1
                elif c == ">" and a_depth > 0:
                    a_depth -= 1
            if p_depth == 0 and b_depth == 0 and c_depth == 0 and a_depth == 0:
                if c == "=" and (i == 0 or decl[i - 1] not in "=!<>") and (i + 1 >= n or decl[i + 1] != "="):
                    in_init = True
                elif c == ",":
                    out.append((start, decl[start:i]))
                    start = i + 1
                    in_init = False
        out.append((start, decl[start:]))
        return out, a_depth

    parts, unclosed = split(track_angles=True)
    if unclosed > 0:
        parts, _ = split(track_angles=False)
    return parts


def _lhs(item: str) -> str:
    """The declarator before its top-level `=` initialiser (or all of `item` without one)."""
    p_depth = b_depth = c_depth = 0
    n = len(item)
    for i, c in enumerate(item):
        if c == "(":
            p_depth += 1
        elif c == ")":
            p_depth = max(0, p_depth - 1)
        elif c == "[":
            b_depth += 1
        elif c == "]":
            b_depth = max(0, b_depth - 1)
        elif c == "{":
            c_depth += 1
        elif c == "}":
            c_depth = max(0, c_depth - 1)
        elif c == "=" and p_depth == 0 and b_depth == 0 and c_depth == 0:
            if (i == 0 or item[i - 1] not in "=!<>") and (i + 1 >= n or item[i + 1] != "="):
                return item[:i]
    return item


def _blank_nested(text: str, *, parens: bool = False) -> str:
    """Same length as `text`, with `[...]`, `{...}`, `<...>` (and `(...)` when `parens`) replaced by spaces."""
    out = list(text)
    p_depth = b_depth = c_depth = a_depth = 0
    for i, c in enumerate(text):
        if parens and c == "(":
            p_depth += 1
            out[i] = " "
        elif parens and c == ")" and p_depth > 0:
            p_depth -= 1
            out[i] = " "
        elif c == "[":
            b_depth += 1
            out[i] = " "
        elif c == "]" and b_depth > 0:
            b_depth -= 1
            out[i] = " "
        elif c == "{":
            c_depth += 1
            out[i] = " "
        elif c == "}" and c_depth > 0:
            c_depth -= 1
            out[i] = " "
        elif c == "<" and p_depth == 0 and b_depth == 0 and c_depth == 0:
            a_depth += 1
            out[i] = " "
        elif c == ">" and a_depth > 0 and p_depth == 0 and b_depth == 0 and c_depth == 0:
            a_depth -= 1
            out[i] = " "
        elif p_depth or b_depth or c_depth or a_depth:
            out[i] = " "
    return "".join(out)


def _volatile_declarators(body: str, decl_start: int, decl_end: int) -> list[int]:
    """Offsets in `body` of each local declarator in `body[decl_start:decl_end]` that is itself `volatile`
    (not `extern`, not `typedef`, not a pointer/reference to `volatile` data)."""
    decl = body[decl_start:decl_end]
    items = _split_declarators(decl)
    if not items:
        return []
    first_lhs = _lhs(items[0][1])
    if _NON_DECL_START.match(first_lhs) or first_lhs.lstrip().startswith(("*", "&", "(")):
        return []
    top0 = _blank_nested(first_lhs, parens=False)
    if _EXTERN_OR_TYPEDEF.search(_blank_nested(top0, parens=True)):
        return []
    m_sep = _PTR_REF_OPEN.search(top0)
    spec_end = m_sep.start() if m_sep else len(top0)
    base_volatile = bool(_VOLATILE.search(top0[:spec_end]))
    hits = []
    for k, (rel_off, item) in enumerate(items):
        if not item.strip():
            continue
        lhs = _lhs(item)
        d = _blank_nested(lhs, parens=False)
        lhs_decl = lhs[spec_end:] if k == 0 else lhs
        d_decl = d[spec_end:] if k == 0 else d
        is_vol = False
        pm = _PAREN_PTR_REF.match(lhs_decl)
        if pm and ("*" in pm.group(1) or "&" in pm.group(1)):
            inner_p = pm.group(1)
            if "*" in inner_p and "&" not in inner_p:
                is_vol = bool(_VOLATILE.search(inner_p[inner_p.rfind("*") + 1:]))
        else:
            d_plain = _blank_nested(d_decl, parens=True)
            if "&" in d_plain:
                is_vol = False
            elif "*" in d_plain:
                is_vol = bool(_VOLATILE.search(d_plain[d_plain.rfind("*") + 1:]))
            else:
                is_vol = base_volatile
        if is_vol:
            hits.append(decl_start + rel_off + (len(item) - len(item.lstrip())))
    return hits


def _register_declarators(body: str, decl_start: int, decl_end: int) -> list[int]:
    """Offsets in `body` of each local declarator in a `register` declaration `body[decl_start:decl_end]`."""
    decl = body[decl_start:decl_end]
    items = _split_declarators(decl)
    if not items:
        return []
    first_lhs = _lhs(items[0][1])
    if _NON_DECL_START.match(first_lhs) or first_lhs.lstrip().startswith(("*", "&", "(")):
        return []
    top0 = _blank_nested(_blank_nested(first_lhs, parens=False), parens=True)
    if _EXTERN_OR_TYPEDEF.search(top0) or not _REGISTER.search(top0):
        return []
    return [decl_start + rel_off + (len(item) - len(item.lstrip())) for rel_off, item in items if item.strip()]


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
    blanked), one entry per occurrence/declarator."""
    found = []
    in_block, _, close_to_open = _brace_info(body)
    depth = _in_parens(body)
    brackets = _in_brackets(body)
    seen_vol: set[tuple[int, int]] = set()
    for m in _VOLATILE.finditer(body):
        if not in_block[m.start()]:
            continue
        span = _enclosing_decl(body, m.start(), depth, close_to_open)
        if span is None or span in seen_vol:
            continue
        seen_vol.add(span)
        for off in _volatile_declarators(body, span[0], span[1]):
            found.append((off, VOLATILE))
    for m in _DO_WHILE_0.finditer(body):
        pair = close_to_open.get(m.start())
        # `do { if (!a) break; g(); } while (0);` is structured single-exit cleanup, not a compiler-steering trick
        if pair is not None and pair[1] == "do" and not _has_direct_break(body, pair[0], m.start()):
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
    """The fakematch patterns in the function bodies of `source`, in order (one per occurrence/declarator).
    Declarations, macros' definitions and data around them aren't looked at."""
    clean = _without_preprocessor(_blank(source))
    out = []
    for start, end in _bodies(clean):
        body = clean[start:end]
        for at, (what, hides) in _scan(body):
            if (what, hides) == ASM and REGISTER_VARIABLE.match(source, start + at):
                continue
            out.append(Finding(source.count("\n", 0, start + at) + 1, what, hides))
    return sorted(out, key=lambda f: (f.line, f.what))


def _register_findings(source: str) -> list[Finding]:
    """Each `register` local declarator in a function body of `source` (one per declarator, for counting in
    `added`)."""
    clean = _without_preprocessor(_blank(source))
    out = []
    for start, end in _bodies(clean):
        body = clean[start:end]
        if not _REGISTER.search(body):
            continue
        in_block, _, close_to_open = _brace_info(body)
        depth = _in_parens(body)
        seen: set[tuple[int, int]] = set()
        for m in _REGISTER.finditer(body):
            if not in_block[m.start()]:
                continue
            span = _enclosing_decl(body, m.start(), depth, close_to_open)
            if span is None or span in seen:
                continue
            seen.add(span)
            for off in _register_declarators(body, span[0], span[1]):
                out.append(Finding(source.count("\n", 0, start + off) + 1, REGISTER[0], REGISTER[1]))
    return sorted(out, key=lambda f: (f.line, f.what))


def _steering(source: str) -> Counter:
    """How many of each trick `source` has, for `added`: its findings, and `register` locals in its function
    bodies."""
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
        out += variant_regs
    return sorted(out, key=lambda f: (f.line, f.what))


def listing(found: list[Finding]) -> str:
    """The findings as lines for an agent: where, what, and what each usually hides. Multiple occurrences of the
    same trick on one line are shown once with their count."""
    items = list(Counter(found).items())
    lines = [
        f"- line {f.line}: {f.what}{f' (x{n})' if n > 1 else ''}: usually {f.hides}"
        for f, n in items[:SHOWN]
    ]
    if len(items) > SHOWN:
        lines.append(f"- and {len(items) - SHOWN} more")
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
