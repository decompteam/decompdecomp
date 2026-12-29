"""The engine's ground floor: the database rows of a project (its settings, its ROM, its symbols), finding a
function by any name an agent uses for it, and the identities of the agents that run on this computer.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import struct
import threading
from pathlib import Path
from typing import NamedTuple

from ... import consoles, hostenv
from ...arch import mips
from ...network import Agent, Network, NetworkError, hash_token
from ...rom import split
from ...rom.symbols import Symbol, SymbolTable
from .common import _ADDRESS


class _OverlayReadError(NetworkError, split.RomError):
    """Ambiguous overlay read: a NetworkError for direct callers and a RomError for the linker."""


class _RomData(NamedTuple):
    """A project's loaded ROM image, mapped segments, and splat tail/bss layout, published atomically as one entry."""

    rom: bytes
    segments: list[split.Segment]
    tails: dict[tuple[int, int, int], int]
    bss_ranges: list[tuple[int, int]]


def _mips_tail_refs(code: bytes, big_endian: bool) -> tuple[set[int], bool]:
    """Addresses formed by `lui` + low-half pairs in MIPS `code`, and whether `code` has an indirect `jr`."""
    count = len(code) // 4
    if not count:
        return set(), False
    words = struct.unpack((">" if big_endian else "<") + f"{count}I", code[:count * 4])
    hi: dict[int, int] = {}
    refs: set[int] = set()
    has_jr = False
    for w in words:
        op = w >> 26
        if op == 0:  # SPECIAL
            funct = w & 0x3F
            rs, rt, rd = (w >> 21) & 0x1F, (w >> 16) & 0x1F, (w >> 11) & 0x1F
            if funct == 0x08 and rs != 31:  # jr to a non-$ra register
                has_jr = True
            elif funct in (0x20, 0x21, 0x22, 0x23, 0x2C, 0x2D, 0x2E, 0x2F):  # add/addu/sub/subu (32/64)
                if rd:
                    if rs in hi and rt not in hi:
                        hi[rd] = hi[rs]
                    elif rt in hi and rs not in hi and funct in (0x20, 0x21, 0x2C, 0x2D):
                        hi[rd] = hi[rt]
                    else:
                        hi.pop(rd, None)
            elif funct == 0x25 and rt == 0 and rs in hi and rd:  # move rd, rs (`or rd, rs, $zero`)
                hi[rd] = hi[rs]
            elif rd:
                hi.pop(rd, None)
        elif op == 0x0F:  # lui
            rt = (w >> 16) & 0x1F
            if rt:
                hi[rt] = (w & 0xFFFF) << 16
        elif op in (0x08, 0x09, 0x18, 0x19, 0x23, 0x27, 0x37):  # addi/addiu/daddi/daddiu/lw/lwu/ld
            rs, rt = (w >> 21) & 0x1F, (w >> 16) & 0x1F
            if rs in hi:
                refs.add((hi[rs] + mips.signed_immediate(w)) & 0xFFFFFFFF)
            hi.pop(rt, None)
        elif op == 0x0D:  # ori
            rs, rt = (w >> 21) & 0x1F, (w >> 16) & 0x1F
            if rs in hi:
                refs.add((hi[rs] | (w & 0xFFFF)) & 0xFFFFFFFF)
            hi.pop(rt, None)
        elif op in (0x0A, 0x0B, 0x0C, 0x0E, 0x20, 0x21, 0x22, 0x24, 0x25, 0x26):  # other GPR-writing I-type ops
            hi.pop((w >> 16) & 0x1F, None)
    return refs, has_jr

# Settings parsed, by their text: GTA San Andreas's are 193 KB, and one request read them 4 to 12 times (a range
# check after a match, 462 times). A few versions are kept: each change of a project's settings is a new text.
SETTINGS_KEPT = 8
_settings: dict[str, dict] = {}
_settings_lock = threading.Lock()


class Core(Network):
    def __init__(self, db_path: str | Path, workspace: Path, claim_ttl: int = 30 * 60):
        super().__init__(db_path, claim_ttl=claim_ttl)
        self.workspace = Path(workspace)
        self._syms: dict[int, SymbolTable] = {}
        self._sym_override: dict[int, SymbolTable] = {}
        self._roms: dict[int, _RomData] = {}
        self._rom_lock = threading.Lock()
        self._xrefs: dict[int, dict] = {}
        self._draft_locks: dict[int, threading.Lock] = {}  # function id -> held while its machine draft is made
        self._headers: dict[tuple, object] = {}  # (project id, header version, for m2c) -> its declarations
        self._asm_names: dict[int, dict] = {}  # project id -> {function id: (size, the names its assembly mentions)}
        self.links: dict = {}  # slug -> collab.Link, for projects joined from a friend's room
        self.rooms: dict = {}  # slug -> collab.Room, for projects this computer shares
        self._remote_ids: dict[str, int] = {}
        self._ops: dict[int, tuple] = {}  # project id -> (the game's layout, look-alike index)
        self._warmed: dict[int, tuple] = {}  # project id -> the layout its briefs' caches were built for
        self._warming: dict[int, threading.Lock] = {}  # project id -> held while they build
        self._diffs: dict[tuple, dict] = {}  # (function, source, context, compiler) -> diff for the GUI
        self.autopilots: dict[str, dict] = {}  # slug -> progress of trying every function's machine draft
        self._cmaps: dict[int, tuple] = {}  # project id -> (what it was built from, compiler map)
        self._cmap_builds: dict[int, threading.Lock] = {}  # project id -> held while its compiler map builds
        self.surveys: dict[str, dict] = {}  # slug -> the judge's compiler survey, running or last
        from ..forkengine import ForkEngine  # forks build on this class's claims, attempts and live view
        from ..permute import Permuter
        from ..twins import Twins
        self.forks = ForkEngine(self)
        self.twins = Twins(self)
        self.permuter = Permuter(self)
        from ..rangecheck import RangeChecks
        self.rangechecks = RangeChecks(self)
        from ..filecompilers import FileCompilers
        self.filecompilers = FileCompilers(self)
        from ..knowledge import Knowledge
        self.knowledge = Knowledge(self)
        from ..readable import Readability
        self.readability = Readability(self)
        from ..drafts import Drafter
        self.drafter = Drafter(self)
        self.find_moved_projects()
        from ..progress import Progress
        self.progress = Progress(self)

    def _project(self, slug: str | None, *, sync: bool = True):
        row = super()._project(slug)
        if (not sync and hasattr(self, "progress") and row["slug"] in self.progress.failed
                and (error := self.progress.errors.get(row["slug"]))):
            # Report failed syncs without another filesystem pass, but let an unknown compiler's warning open.
            raise NetworkError(error)
        if sync and hasattr(self, "progress") and self.project_missing(row) is None:
            self.progress.sync(row["slug"], background=True)  # (a look at it, not use: Progress.hot)
            row = super()._project(row["slug"])
        return row

    @staticmethod
    def cfg(proj) -> dict:
        """A project's settings. Shared by everyone who reads the same version of them: read it, never change it
        (_update_cfg changes settings; code that edits a copy parses its own, json.loads(proj["config"]))."""
        text = proj["config"]
        with _settings_lock:
            parsed = _settings.get(text)
        if parsed is None:
            parsed = json.loads(text)
            with _settings_lock:
                if len(_settings) >= SETTINGS_KEPT:
                    _settings.pop(next(iter(_settings)))  # the oldest version
                _settings[text] = parsed
        return parsed

    def find_moved_projects(self) -> list[str]:
        """Projects whose folder isn't where it was, found again in this workspace by their name: a whole Decomp
        folder copied to another computer, user name or Linux keeps its projects (their folders were stored as
        absolute paths: /home/decomp/Decomp/... inside the old Windows install's WSL)."""
        moved = []
        for row in self.store.all("SELECT id, slug, root FROM projects"):
            here = self.workspace / row["slug"]
            if row["root"] and not Path(row["root"]).exists() and here.is_dir():
                with self.store.tx() as db:
                    cfg = json.loads(db.execute("SELECT config FROM projects WHERE id=?", (row["id"],)).fetchone()["config"])
                    old_root = Path(row["root"])
                    for key in ("progress_folder", "save_folder"):
                        if cfg.get(key) and Path(cfg[key]).is_relative_to(old_root):
                            cfg[key] = str(here / Path(cfg[key]).relative_to(old_root))
                        db.execute("UPDATE projects SET config=? WHERE id=?", (json.dumps(cfg), row["id"]))
                    db.execute("UPDATE projects SET root=? WHERE id=?", (str(here), row["id"]))
                moved.append(row["slug"])
        return moved

    def project_missing(self, proj) -> str | None:
        """Why the project's folder isn't on disk, in a sentence, or None when it is there.

        Its folder holds the game and everything made from it, so a project without one can't be opened; its database
        records are all that is left, and removing the project is the way out. A folder that moved within this
        workspace is found again by its name first (find_moved_projects): that project isn't missing any more."""
        root = str(proj["root"] or "")
        if root and Path(root).is_dir():
            return None
        if root and self.find_moved_projects():
            row = self.store.one("SELECT root FROM projects WHERE id=?", proj["id"])
            if row is not None and row["root"] and Path(row["root"]).is_dir():
                return None
        where = f": {hostenv.shown_path(root)}" if root else ""
        return (f"Its folder is missing{where}. Put it back where it was (with the game in it), or remove the project "
                "from decompdecomp: its matches and notes go with its database records.")

    def is_rom(self, proj) -> bool:
        return self.cfg(proj).get("kind") == "rom"

    def _keeps_set_aside_list(self, fn) -> bool:
        return not self.is_rom(self.store.one("SELECT * FROM projects WHERE id=?", fn["project_id"]))

    def unmatch(self, function: str, project: str | None = None) -> None:
        if (fork := self.fork_slug(project)):
            self.forks.unmatch(fork, function)
            return
        super().unmatch(function, project)

    def console(self, proj) -> consoles.Console:
        """The project's console (consoles/): what the engine asks, instead of comparing platform names."""
        return consoles.of(self.cfg(proj))

    def project_row(self, slug: str, *, sync: bool = True):
        return self._project(slug, sync=sync)

    def recheck(self, slug: str, log=print, only_if_updated: bool = False) -> str | None:
        """Look at a project again with what this version of decompdecomp knows: its console's work for projects made
        before (Console.on_start: a DS project's functions found and its pieces of functions merged), the compiler
        range checks to weigh again, and code no compiler makes set aside (by its shape, or as agents' notes agree no C
        makes it). The "Check again" button; and before helpers start, once after each update (only_if_updated), so
        what a new version finds reaches every project that gets work, not every project at once. Returns what changed, as a sentence; None when nothing was done
        (checked by this version already, or a room member's copy: its host checks)."""
        from ... import __version__

        row = self.project_row(slug)
        if slug in self.links or (only_if_updated and self.cfg(row).get("checked") == __version__):
            return None
        if self.is_rom(row):
            self.rangechecks.reopen(slug)
        last = self.store.one("SELECT COALESCE(MAX(id), 0) AS id FROM events WHERE project_id=?", row["id"])["id"]
        self.console(row).on_start(self, slug, log=log)
        n = self.not_c_from_notes(slug) + self.twins.set_aside_asm(self.project_row(slug))
        # what the console's work did, it said in the feed ("8 pieces of functions ... joined"): in the answer too
        done = [r["detail"] for r in self.store.all("SELECT detail FROM events WHERE project_id=? AND id>? AND "
                                                     "kind='analysis' ORDER BY id", row["id"], last)]
        self._update_cfg(slug, lambda cfg: cfg.update(checked=__version__))
        if n:
            done.append(f"{n} more function{'' if n == 1 else 's'} set aside, as no C makes them")
        said = "; ".join(done) or "nothing new"
        with self.store.tx() as db:
            self._event(db, row["id"], None, "analysis", f"decompdecomp {__version__}: {said}")
        return said

    def fork_slug(self, project: str | None, *, sync: bool = True) -> str | None:
        """The slug when `project` is a fork of a public decomp, else None."""
        try:
            proj = self._project(project, sync=sync)
        except NetworkError:
            return None
        return proj["slug"] if self.cfg(proj).get("kind") == "fork" else None

    def _rom_only(self, project: str | None, what: str) -> None:
        if self.fork_slug(project):
            raise NetworkError(f"{what} is for ROM projects. In a fork, the project's own headers and source files are "
                               "the shared context: use read_file, search_code and edit_file")

    def symbols(self, project_id: int) -> SymbolTable:
        if project_id in self._sym_override:
            return self._sym_override[project_id]
        if project_id not in self._syms:
            rows = self.store.all("SELECT name, address, size, kind FROM symbols WHERE project_id=? "
                                  "ORDER BY address, rowid", project_id)
            table = SymbolTable([Symbol(r["name"], r["address"], r["size"], r["kind"]) for r in rows])
            # One name per address, the last one given; a name that the address's other name hid still resolves.
            # Names are unique, so two at one address are overlay twins (#117 review) or two overlays' data.
            for r in rows:
                if r["name"] not in table.by_name:
                    table.alias(Symbol(r["name"], r["address"], r["size"], r["kind"]))
            self._syms[project_id] = table
        return self._syms[project_id]

    def _rom_data(self, proj) -> _RomData:
        """Load and cache a project's ROM bytes, segments, and splat tail/bss layout as one atomic entry.

        All four fields are published together only after `splat.yaml` finishes parsing, serialized under `_rom_lock`,
        so concurrent first compiles wait for the complete entry rather than seeing the ROM loaded with empty tails
        (which would make `verify_data` skip constants in the tail).
        """
        pid = proj["id"]
        entry = self._roms.get(pid)
        if entry is not None:
            return entry
        with self._rom_lock:
            entry = self._roms.get(pid)
            if entry is not None:
                return entry
            cfg = self.cfg(proj)
            root = Path(proj["root"])
            rom = (root / cfg["rom"]["file"]).read_bytes()
            segs = [split.Segment(**s) for s in cfg["segments"]]
            tails, bss_ranges = self._load_rom_layout(root, len(rom), cfg)
            entry = _RomData(rom, segs, tails, bss_ranges)
            self._roms[pid] = entry
            return entry

    def _clear_rom_cache(self, pid: int) -> None:
        with self._rom_lock:
            self._roms.pop(pid, None)

    def _rom(self, proj) -> tuple[bytes, list[split.Segment]]:
        cached = self._rom_data(proj)
        return cached.rom, cached.segments

    @staticmethod
    def _load_rom_layout(root: Path, rom_size: int, cfg: dict) -> tuple[dict[tuple[int, int, int], int], list[tuple[int, int]]]:
        """Per-segment ROM tail bounds and declared `.bss` ranges from the project's splat config, or empty for
        non-splat layouts and when no readable splat config is on disk (never fall back to unmapped gaps, which
        would lose `main`'s `.bss` protection)."""
        if consoles.of(cfg).layout != "splat" or not root.is_dir():
            return {}, []
        import yaml

        for path in sorted(root.glob("*.yaml")):
            try:
                loaded = split.splat_tail_layout(path, rom_size)
            except (OSError, yaml.YAMLError, ValueError, TypeError, KeyError):
                continue
            if loaded is not None:
                return loaded
        return {}, []

    def _tail_jump_table_bytes(self, proj, seg: split.Segment, rom: bytes, end: int, addr: int, n: int,
                               big_endian: bool) -> int:
        """Number of verified jump-table bytes at `addr` in `seg`'s tail (clamped to `n`), or 0 if not a jump table."""
        at = seg.rom_start + addr - seg.vram
        seg_vram_end = seg.vram + (seg.rom_end - seg.rom_start)
        fmt = ">I" if big_endian else "<I"
        w0, w1 = struct.unpack_from(">2I" if big_endian else "<2I", rom, at)
        if w0 % 4 or w1 % 4 or not (seg.vram <= w0 < seg_vram_end and seg.vram <= w1 < seg_vram_end):
            return 0
        rows = self.store.all(
            "SELECT vram, size, rom_offset, target, relocs FROM functions "
            "WHERE project_id=? AND vram<=? AND vram+size>? AND target IS NOT NULL",
            proj["id"], w0, w0)
        fn = next((r for r in rows if r["rom_offset"] is not None
                   and seg.rom_start + r["vram"] - seg.vram == r["rom_offset"]), None)
        if fn is None:
            return 0
        fn_lo, fn_hi = fn["vram"], fn["vram"] + fn["size"]
        if not (fn_lo <= w1 < fn_hi) or (w0 == fn_lo and w1 == fn_lo):
            return 0
        refs, has_jr = _mips_tail_refs(fn["target"], big_endian)
        if not has_jr:
            return 0
        refs |= {ref_addr for _, _, ref_addr in json.loads(fn["relocs"] or "[]")}
        run_start = addr
        while run_start - 4 >= seg_vram_end:
            prev_at = seg.rom_start + (run_start - 4) - seg.vram
            w, = struct.unpack_from(fmt, rom, prev_at)
            if w % 4 or not (fn_lo <= w < fn_hi):
                break
            run_start -= 4
        if not any(run_start <= ref <= addr and ref % 4 == 0 for ref in refs):
            return 0
        limit = min(n, end - at)
        valid = 0
        while valid + 4 <= limit:
            w, = struct.unpack_from(fmt, rom, at + valid)
            if w % 4 or not (fn_lo <= w < fn_hi):
                break
            valid += 4
        return valid

    def _read_tail(self, proj, addr: int, n: int) -> tuple[bytes, str] | None:
        """Read a verified switch jump table from the immediately preceding segment's trailing `bin` gap (#312).

        Used by `read_data` when no mapped segment covers `addr`. Because an unsplit overlay's `bin` gap in ROM
        extends past its `.rodata` into `.data`, unlabelled overlay `.bss`, and megabytes of unrelated assets, this
        rejects declared `.bss` ranges, never skips over a closer mapped segment (like `main`), and returns bytes
        only for a contiguous run of aligned pointers into a function of that segment that actually jumps through
        the table.
        """
        if n < 0 or addr % 4:
            return None
        cached = self._rom_data(proj)
        rom, segs, tails, bss_ranges = cached.rom, cached.segments, cached.tails, cached.bss_ranges
        if any(lo <= addr < hi for lo, hi in bss_ranges):
            return None
        if any(s.contains(addr, 1) for s in segs):
            return None
        # Pick the immediately preceding mapped segment(s) in VRAM across ALL segments, not just ones with tails,
        # so a segment with no tail (like `main`) is never skipped in favor of an earlier overlay's multi-MB bin gap.
        preceding = [(s.vram + (s.rom_end - s.rom_start), s) for s in segs
                     if s.vram + (s.rom_end - s.rom_start) <= addr]
        if not preceding:
            return None
        nearest = max(vram_end for vram_end, _ in preceding)
        vram_ceil = min(
            [*(lo for lo, _ in bss_ranges if lo > addr), *(s.vram for s in segs if s.vram > addr)],
            default=1 << 32,
        )
        best = []
        for vram_end, s in preceding:
            if vram_end != nearest:
                continue
            end = min(split.tail_end(s, segs, len(rom), tails), s.rom_start + vram_ceil - s.vram)
            if end > s.rom_end and s.rom_start + addr - s.vram + 8 <= end:
                best.append((s, end))
        offsets = {s.rom_start + addr - s.vram for s, _ in best}
        if len(offsets) != 1:
            return None
        seg, end = best[0]
        at = offsets.pop()
        big_endian = bool(self.cfg(proj).get("big_endian", True))
        jtbl_len = self._tail_jump_table_bytes(proj, seg, rom, end, addr, n, big_endian)
        if not jtbl_len:
            return None
        return rom[at:at + jtbl_len], seg.name

    def reader(self, proj, fn=None):
        """Read helpers and constants from the caller's overlay (and its `.rodata` bin tail, #312), then
        unambiguous shared segments."""
        cached = self._rom_data(proj)
        caller = (fn["vram"], fn["size"], fn["rom_offset"]) if fn is not None else None
        return split.rom_reader(cached.rom, cached.segments, cached.tails, caller, error=_OverlayReadError)

    def _function(self, name: str, project: str | None):
        """Functions can also be named by address (0x80001234), handy for agents reading assembly, and the way
        agents write names they read elsewhere (see _loose_functions)."""
        if project:
            self._project(project)
        m = _ADDRESS.match(name.strip()) if name else None
        if m:
            proj = self._project(project)
            row = self.store.one("SELECT * FROM functions WHERE project_id=? AND vram=?", proj["id"], int(m.group(1), 16))
            if row is not None:
                return row
        try:
            return super()._function(name, project)
        except NetworkError as e:
            rows = self._loose_functions(name, project) if name else []
            if len(rows) == 1:
                return rows[0]
            if rows:
                raise NetworkError(self._ambiguous(name, rows)) from None
            near = self._near_names(name, project) if name else []
            if near:
                raise NetworkError(f"{e}. Did you mean: {', '.join(near)}?") from None
            raise

    def _near_names(self, name: str, project: str | None, n: int = 5) -> list[str]:
        """Function names close to one that doesn't exist (a typo, another spelling of the symbol)."""
        import difflib

        try:
            proj = self._project(project)
        except NetworkError:
            return []
        sym = name.strip().strip("`'\"").split("@", 1)[0].split("(", 1)[0].strip()
        if len(sym) < 3:
            return []
        rows = self.store.all("SELECT name FROM functions WHERE project_id=? AND (name LIKE ? OR name LIKE ?) LIMIT 4000",
                              proj["id"], f"%{sym[-6:]}%", f"{sym[:4]}%")
        names = [r["name"] for r in rows]
        return difflib.get_close_matches(sym, names, n=n, cutoff=0.6) or [x for x in names if sym in x][:n]

    def _loose_functions(self, name: str, project: str | None) -> list:
        """Functions an agent may mean by a name that isn't stored as such: the plain symbol of a function whose
        name repeats across a fork's files (stored as symbol@unit), symbol@unit for one that doesn't repeat,
        Class::method, a name with its parameter list or in quotes."""
        try:
            proj = self._project(project)
        except NetworkError:
            return []
        text = name.strip().strip("`'\"").strip()
        sym, _, unit = text.partition("@")
        unit, _, nth = unit.partition("#")
        sym = sym.split("(", 1)[0].strip()
        if not sym:
            return []
        # A C++ function as written (`InitFog`, `CDriver::CalcSpeed`) is found by its demangled name, which starts
        # with its return type and convention (`bool __cdecl InitFog(...)`, `public: float __thiscall
        # CDriver::CalcSpeed(float)`): agents sent those and got "no function" back
        like = sym.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self.store.all(
            "SELECT * FROM functions WHERE project_id=? AND (name=? OR substr(name,1,?)=? "
            "OR json_extract(meta,'$.symbol')=? OR json_extract(meta,'$.real')=? "  # (a PC game's: rename_symbol)
            "OR substr(json_extract(meta,'$.demangled'),1,?)=? "
            "OR json_extract(meta,'$.demangled') LIKE ? ESCAPE '\\') ORDER BY name",
            proj["id"], sym, len(sym) + 1, sym + "@", sym, sym, len(sym) + 1, sym + "(", f"% {like}(%")
        if not rows and "::" not in sym and len(sym) >= 4:  # a method by its own name: Class::sym
            rows = self.store.all("SELECT * FROM functions WHERE project_id=? AND json_extract(meta,'$.demangled') "
                                  "LIKE ? ESCAPE '\\' ORDER BY name", proj["id"], f"%::{like}(%")
        if unit:
            rows = ([r for r in rows if r["unit"] == unit] or [r for r in rows if r["unit"].endswith(unit)]
                    or [r for r in rows if r["unit"].startswith(unit)] or [r for r in rows if unit in r["unit"]])
        if nth.isdigit() and len(rows) > 1:
            rows = [r for r in rows if (json.loads(r["meta"] or "{}").get("nth", 0) + 1) == int(nth)] or rows
        return [r for r in rows if r["status"] != "nosource"] or rows  # ones in files without source can't be worked on

    @staticmethod
    def _ambiguous(name: str, rows: list) -> str:
        listing = "\n".join(f"- {r['name']} ({r['status']}, {r['n_insns']} instructions)" for r in rows[:12])
        more = f"\n... and {len(rows) - 12} more" if len(rows) > 12 else ""
        return (f"{name!r} is the name of {len(rows)} functions in different files; pass the full name:\n"
                f"{listing}{more}")

    def resolve_function(self, agent: Agent | None, project: str | None, name: str) -> str:
        """The stored name for what an agent calls a function: when a plain name fits several, the one the agent
        holds a claim on."""
        try:
            return self._function(name, project)["name"]
        except NetworkError:
            rows = self._loose_functions(name, project) if name else []
            held = self.store.all("SELECT f.id, f.unit FROM claims c JOIN functions f ON f.id=c.function_id "
                                  "WHERE c.agent_id=?", agent.id) if agent else []
            if held and len(rows) > 1:  # one it holds, else the one in the file (or module) it works in
                ids, units = {h["id"] for h in held}, {h["unit"] for h in held}
                modules = {u.split("/", 1)[0] for u in units}
                for pick in ([r for r in rows if r["id"] in ids], [r for r in rows if r["unit"] in units],
                             [r for r in rows if r["unit"].split("/", 1)[0] in modules]):
                    if len(pick) == 1:
                        return pick[0]["name"]
            raise

    def _update_cfg(self, slug: str, change) -> dict:
        """Change a project's config in one transaction (change(cfg) edits it in place)."""
        proj = self._project(slug)
        with self.store.tx() as db:
            cfg = json.loads(db.execute("SELECT config FROM projects WHERE id=?", (proj["id"],)).fetchone()["config"])
            change(cfg)
            db.execute("UPDATE projects SET config=? WHERE id=?", (json.dumps(cfg), proj["id"]))
        self.progress.sync(slug, force=True)
        return cfg

    def local_agent(self, name: str) -> tuple[Agent, str]:
        """An agent identity for one runner on this machine (created on first use)."""
        row = self.store.one("SELECT id FROM agents WHERE name=?", name)
        # Saves can credit room members (@name) or older helpers with long names. Those labels aren't valid
        # new runner names; keep existing identities, and give new ones a stable name without merging credits.
        if row is None and (not name or len(name) > 40 or not all(c.isalnum() or c in "-_." for c in name)):
            suffix = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
            label = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-._") or "restored"
            name = f"{label[:27]}-{suffix}"
            row = self.store.one("SELECT id FROM agents WHERE name=?", name)
        if row is not None:
            token = "dn_" + secrets.token_urlsafe(24)
            with self.store.tx() as db:
                db.execute("UPDATE agents SET token_hash=?, origin='local' "
                           "WHERE id=?", (hash_token(token), row["id"]))
        else:
            token = self.register_agent(name, "you", trusted=True, origin="local")
        return self.authenticate(token), token
