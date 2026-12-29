"""Rooms (collab.py), the engine's side: a project linked to a friend's room forwards claims and attempts to
the host, and the host's events (matches, notes, the header, the layout) arrive here.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time

from ...consoles import ROM, Console
from ...network import Agent, NetworkError, _min_cap, is_limit_exempt, max_attempts_of
from ...rom.symbols import AUTO_NAME, Symbol

_ROOM_CLAIM_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class RoomMixin:
    def link_project(self, slug: str, info: dict, client=None, start: bool = True, *, sync: bool = True):
        from ..collab import Link

        proj = self._project(slug, sync=sync)
        cfg = json.loads(proj["config"])  # a copy of its own: changed below
        old_link = cfg.get("link") or {}
        same_room = old_link.get("room") == info.get("room") and (
            str(old_link.get("url") or "").rstrip("/") == str(info.get("url") or "").rstrip("/"))
        queued = old_link.get("saved_progress") if same_room else None
        info = dict(info)
        info.pop("saved_progress", None)
        if queued:
            info["saved_progress"] = queued
        cfg["link"] = info
        with self.store.tx() as db:
            db.execute("UPDATE projects SET config=? WHERE id=?", (json.dumps(cfg), proj["id"]))
        link = Link(self, slug, info["url"], info["room"], info["token"], info["member"], client=client, sync=sync)
        self.links[slug] = link
        if start:
            link.run()
        return link

    def restore_links(self) -> None:
        for p in self.store.all("SELECT slug, config FROM projects"):
            info = json.loads(p["config"]).get("link")
            if info and p["slug"] not in self.links:
                try:
                    self.link_project(p["slug"], info, sync=False)
                except Exception:  # (a locked database, say) the rooms after it still link
                    logging.getLogger("decompdecomp").exception("could not reconnect %s to its room", p["slug"])

    def unlink(self, slug: str) -> None:
        link = self.links.pop(slug, None)
        if link is not None:
            link.stop()
            try:
                link._req("POST", "/collab/leave", {})
            except NetworkError:
                pass
        proj = self._project(slug)
        cfg = json.loads(proj["config"])  # a copy of its own: changed below
        cfg.pop("link", None)
        with self.store.tx() as db:
            db.execute("UPDATE projects SET config=? WHERE id=?", (json.dumps(cfg), proj["id"]))
            db.execute(
                "DELETE FROM room_claim_sessions WHERE function_id IN "
                "(SELECT id FROM functions WHERE project_id=?)",
                (proj["id"],),
            )

    def _link(self, project: str | None):
        if not self.links:
            return None
        try:
            return self.links.get(self._project(project)["slug"])
        except NetworkError:
            return None

    def effective_max_attempts(self, proj, extra_cap: int = 0) -> int:
        """Per-function helper attempt cap (0 = no limit): on a room guest, the host's cap applies too (when
        multiple limits are set, the lowest positive one wins)."""
        local = max_attempts_of(self.cfg(proj)) if proj is not None else 0
        link = self.links.get(proj["slug"]) if proj is not None and self.links else None
        remote = link.max_attempts if link is not None else 0
        return _min_cap(local, remote, extra_cap)

    def _room_link_for(self, fn, proj=None):
        if not self.links:
            return None
        slug = proj["slug"] if proj is not None else None
        if slug is None:
            keys = fn.keys()
            pid = fn["project_id"] if "project_id" in keys else None
            if pid is None:
                row = self.store.one("SELECT project_id FROM functions WHERE id=?", fn["id"])
                pid = row["project_id"] if row is not None else None
            if pid is not None:
                p = self.store.one("SELECT slug FROM projects WHERE id=?", pid)
                slug = p["slug"] if p is not None else None
        return self.links.get(slug) if slug else None

    def _max_attempt_id(self) -> int:
        saved = self.store.one("SELECT COALESCE(MAX(id), 0) AS m FROM attempts")["m"]
        unsaved = self.store.unsaved[-1][0] if self.store.unsaved else 0
        return max(saved, unsaved)

    def _claim_start_attempt_id(self, fn_id: int, agent_id: int, claimed_at: float) -> int:
        row = self.store.one(
            "SELECT COALESCE(MAX(id), 0) AS m FROM attempts "
            "WHERE function_id=? AND agent_id=? AND created_at < ?",
            fn_id, agent_id, claimed_at, tries=True,
        )
        return row["m"] if row is not None else 0

    def _room_claim_session(self, link, fn_id: int, *, agent_id: int | None = None):
        """Guest side: persisted claim session for `fn_id` in `link`'s room, joined with `claims` so ended or
        expired claims are never mistaken for active ones, and keyed by `function_id` so renames and restarts
        keep the same claim_id and starting counts."""
        sql = (
            "SELECT s.function_id, s.agent_id, s.claim_id, s.host_base, s.local_base, s.start_attempt_id "
            "FROM room_claim_sessions s "
            "JOIN claims c ON c.function_id=s.function_id AND c.agent_id=s.agent_id "
            "WHERE s.function_id=? AND s.room=? AND s.member=?"
        )
        args: list = [fn_id, link.room, link.member]
        if agent_id is not None:
            sql += " AND s.agent_id=?"
            args.append(agent_id)
        return self.store.one(sql, *args)

    def _clear_room_claim_session(self, fn_id: int, agent_id: int | None = None) -> None:
        with self.store.tx() as db:
            if agent_id is None:
                db.execute("DELETE FROM room_claim_sessions WHERE function_id=?", (fn_id,))
            else:
                db.execute("DELETE FROM room_claim_sessions WHERE function_id=? AND agent_id=?",
                           (fn_id, agent_id))

    def _anchor_room_claim(self, link, fn, agent: Agent) -> None:
        """Guest side: after claiming `fn` on the host and locally, persist (or refresh) its claim session
        keyed by `fn["id"]`. Reuses an existing session for the same `(fn_id, agent_id, room, member)` across
        renewals and host lease-expiry reclaims so earlier compiles of this local claim are never double-counted."""
        if is_limit_exempt(agent):
            return
        host_used = link.pop_claimed_attempts(fn["name"], agent.id)
        if host_used is None:
            host_attempts, has_room = link.host_attempts_snapshot()
            if fn["name"] in host_attempts or has_room:
                host_used = host_attempts.get(fn["name"], 0)
            else:
                return
        local_now = self._local_helper_attempts(fn)
        max_aid = self._max_attempt_id()
        now = time.time()
        with self.store.tx() as db:
            old = db.execute(
                "SELECT agent_id, room, member, claim_id, host_base, local_base, start_attempt_id "
                "FROM room_claim_sessions WHERE function_id=?",
                (fn["id"],),
            ).fetchone()
            if (old is not None and old["agent_id"] == agent.id
                    and old["room"] == link.room and old["member"] == link.member):
                done = max(0, local_now - old["local_base"])
                new_host_base = max(old["host_base"], max(0, host_used - done))
                if new_host_base != old["host_base"]:
                    db.execute(
                        "UPDATE room_claim_sessions SET host_base=?, updated_at=? WHERE function_id=?",
                        (new_host_base, now, fn["id"]),
                    )
            else:
                db.execute(
                    "INSERT OR REPLACE INTO room_claim_sessions"
                    "(function_id, agent_id, room, member, claim_id, host_base, local_base, start_attempt_id, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (fn["id"], agent.id, link.room, link.member, secrets.token_hex(8),
                     host_used, local_now, max_aid, now),
                )

    def _note_room_reported(self, fn_id: int, claim_id: str, compiles: int, host_total: int) -> None:
        if not claim_id:
            return
        new_base = max(0, int(host_total) - max(0, int(compiles)))
        row = self.store.one("SELECT claim_id, host_base FROM room_claim_sessions WHERE function_id=?", fn_id)
        if row is not None and row["claim_id"] == claim_id and new_base > row["host_base"]:
            with self.store.tx() as db:
                db.execute(
                    "UPDATE room_claim_sessions SET host_base=MAX(host_base, ?), updated_at=? "
                    "WHERE function_id=? AND claim_id=?",
                    (new_base, time.time(), fn_id, claim_id),
                )

    def _begin_room_claim_session(self, link, fn, agent: Agent) -> bool:
        """Guest side: ensure a persisted claim session exists for `fn` before compiling, so unclaimed
        compile_and_diff / try_recipes calls count immediately in helper_attempts and send a stable claim_id."""
        if link is None or fn is None or fn["status"] != "open" or is_limit_exempt(agent):
            return False
        now = time.time()
        if self.store.one("SELECT 1 FROM claims WHERE function_id=? AND expires_at < ?", fn["id"], now):
            with self.store.tx() as db:
                self._expire_claims(db)
        if self._room_claim_session(link, fn["id"], agent_id=agent.id) is not None:
            return False
        name = fn["name"]
        local_now = self._local_helper_attempts(fn)
        host_attempts, has_room = link.host_attempts_snapshot()
        host_base = host_attempts.get(name, 0) if (name in host_attempts or has_room) else local_now
        start_aid = self._max_attempt_id()
        local_base = local_now
        claim = self.store.one("SELECT claimed_at FROM claims WHERE function_id=? AND agent_id=?",
                               fn["id"], agent.id)
        if claim is not None:
            st = self.stall_status(fn["id"], agent.id)
            if st["compiles"] > 0:
                local_base = max(0, local_now - st["compiles"])
                host_base = max(0, host_base - st["compiles"]) if (name in host_attempts or has_room) else local_base
                start_aid = self._claim_start_attempt_id(fn["id"], agent.id, claim["claimed_at"] or 0.0)
        with self.store.tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO room_claim_sessions"
                "(function_id, agent_id, room, member, claim_id, host_base, local_base, start_attempt_id, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (fn["id"], agent.id, link.room, link.member, secrets.token_hex(8),
                 host_base, local_base, start_aid, now),
            )
        return True

    def _discard_empty_room_session(self, link, fn, agent: Agent) -> None:
        """Drop a speculatively created unclaimed room session when the compile didn't acquire a local claim."""
        if link is None or fn is None:
            return
        if not self.store.one("SELECT 1 FROM claims WHERE function_id=? AND agent_id=?", fn["id"], agent.id):
            self._clear_room_claim_session(fn["id"], agent.id)

    def helper_attempts(self, fn, *, proj=None, include_room: bool = True) -> int:
        """Helper attempts on `fn` that count toward max_attempts: on a room guest, reflects the host's synced
        count plus any local helper compiles in an active claim (claimed or auto-claimed on compile)."""
        link = self._room_link_for(fn, proj) if include_room else None
        if link is None:
            return self._local_helper_attempts(fn)
        name = fn["name"] if "name" in fn.keys() else None
        if name is None:
            row = self.store.one("SELECT name FROM functions WHERE id=?", fn["id"])
            name = row["name"] if row is not None else None
        host_attempts, has_room_counts = link.host_attempts_snapshot()
        session = self._room_claim_session(link, fn["id"])
        if session is not None:
            local = self._local_helper_attempts(fn)
            claim_total = session["host_base"] + max(0, local - session["local_base"])
            host_known = host_attempts.get(name, 0) if name else 0
            return max(host_known, claim_total)
        if name and (name in host_attempts or has_room_counts):
            return host_attempts.get(name, 0)
        return self._local_helper_attempts(fn)

    def helper_attempts_map(self, rows, cap: int = 0, *, proj=None, include_room: bool = True) -> dict[int, int]:
        """Function id -> helper attempts for `rows`: on a room guest, folds in the host's synced helper counts
        plus any local helper compiles on held claims so _open_under_cap, _ruled_out and nothing_to_claim see
        the room's real totals."""
        if not include_room or not self.links or not rows:
            return self._local_helper_attempts_map(rows, cap)
        link = self._room_link_for(rows[0], proj)
        if link is None:
            return self._local_helper_attempts_map(rows, cap)
        host_attempts, has_room_counts = link.host_attempts_snapshot()
        missing_names = [r["id"] for r in rows if "name" not in r.keys()]
        id_to_name: dict[int, str] = {}
        if missing_names:
            for r in self.store.all(
                "SELECT id, name FROM functions WHERE id IN (SELECT value FROM json_each(?))",
                json.dumps(missing_names),
            ):
                id_to_name[r["id"]] = r["name"]
        names = {r["id"]: (r["name"] if "name" in r.keys() else id_to_name.get(r["id"], "")) for r in rows}
        pid = proj["id"] if proj is not None else (rows[0]["project_id"] if "project_id" in rows[0].keys() else None)
        if pid is None:
            p = self.store.one("SELECT project_id FROM functions WHERE id=?", rows[0]["id"])
            pid = p["project_id"] if p is not None else None
        sessions: dict[int, tuple[int, int]] = {}
        if pid is not None:
            for s in self.store.all(
                "SELECT s.function_id, s.host_base, s.local_base "
                "FROM room_claim_sessions s "
                "JOIN claims c ON c.function_id=s.function_id AND c.agent_id=s.agent_id "
                "JOIN functions f ON f.id=s.function_id "
                "WHERE f.project_id=? AND s.room=? AND s.member=?",
                pid, link.room, link.member,
            ):
                sessions[s["function_id"]] = (s["host_base"], s["local_base"])
        claimed_rows = []
        fallback_rows = []
        for r in rows:
            fid = r["id"]
            name = names[fid]
            if fid in sessions:
                claimed_rows.append(r)
            elif not (name and (name in host_attempts or has_room_counts)):
                fallback_rows.append(r)
        # Active claims use cap=0 so exempt local tries are always subtracted even when local < cap.
        local_claimed = self._local_helper_attempts_map(claimed_rows, 0) if claimed_rows else {}
        local_fallback = self._local_helper_attempts_map(fallback_rows, cap) if fallback_rows else {}
        out: dict[int, int] = {}
        for r in rows:
            fid = r["id"]
            name = names[fid]
            if fid in sessions:
                host_at_claim, local_at_claim = sessions[fid]
                claim_total = host_at_claim + max(0, local_claimed[fid] - local_at_claim)
                host_known = host_attempts.get(name, 0) if name else 0
                out[fid] = max(host_known, claim_total)
            elif name and (name in host_attempts or has_room_counts):
                out[fid] = host_attempts.get(name, 0)
            else:
                out[fid] = local_fallback[fid]
        return out

    def _room_claim_report(self, link, fn, agent: Agent) -> tuple[int, str]:
        """Guest side: (non-exempt compiles in `agent`'s current claim of `fn`, stable claim_id).
        Uses the persisted session's monotonic start_attempt_id so back-to-back claims inside the same
        coarse clock tick never bleed into each other, and mid-claim renames or guest restarts keep the
        same claim_id."""
        if is_limit_exempt(agent):
            return 0, ""
        session = self._room_claim_session(link, fn["id"], agent_id=agent.id)
        if session is None:
            return 0, ""
        compiles = self.store.one(
            "SELECT COUNT(*) AS n FROM attempts WHERE function_id=? AND agent_id=? AND id > ?",
            fn["id"], agent.id, session["start_attempt_id"], tries=True,
        )["n"]
        return compiles, session["claim_id"]

    def room_release(self, link, agent: Agent, fn, notes: str = "", not_c: bool = False) -> None:
        """Guest side: flush any queued compile reports, release `fn` on the host with this claim's compile count
        and claim_id so none are lost on release/stop/pause, and refresh local room tracking."""
        link.flush_reports()
        compiles, claim_id = self._room_claim_report(link, fn, agent)
        known = self.helper_attempts(fn)
        try:
            link.release(agent, fn["name"], notes=notes, not_c=not_c, compiles=compiles, claim_id=claim_id)
        except NetworkError as e:
            # If the host lease already expired (or the guest compiled without claiming on the host first),
            # /collab/release still credited `compiles` before net.release failed; let the caller drop its local
            # claim instead of wedging the helper on it.
            if "don't hold a claim" not in str(e):
                raise
            link.note_host_attempts(fn["name"], known)
            self._clear_room_claim_session(fn["id"], agent.id)
            return
        self._clear_room_claim_session(fn["id"], agent.id)

    def record_room_tries(self, slug: str, name: str, agent: Agent, reported: int, *,
                          renew: bool = False, claim_id: str = "", close: bool = False) -> int | None:
        """Host side: idempotently count a room guest's local helper compiles (live or on release) that didn't
        already reach the host via /collab/best, persisted in room_tries under the guest's `claim_id` so host
        restarts and expired-then-reclaimed leases never double-count. Also renews any active host claim lease
        when `renew` and closes the claim_id on release so replayed reports can't inflate the count."""
        try:
            fn = self._function(name, slug)
        except NetworkError:
            return None
        if fn["status"] != "open":
            return self.helper_attempts(fn)
        exempt = is_limit_exempt(agent)
        valid_id = bool(claim_id and _ROOM_CLAIM_ID.match(claim_id))
        record = valid_id and not exempt and (reported > 0 or close)
        if not renew and not record:
            return self.helper_attempts(fn)
        now = time.time()
        with self.store.tx() as db:
            if renew:
                db.execute(
                    "UPDATE claims SET expires_at=MAX(COALESCE(expires_at, 0), ?) "
                    "WHERE function_id=? AND agent_id=?",
                    (now + self.claim_ttl, fn["id"], agent.id),
                )
            if record:
                self.store.save_tries()
                row = db.execute(
                    "SELECT credited, best_recorded, reported, closed FROM room_tries "
                    "WHERE function_id=? AND agent_id=? AND claim_id=?",
                    (fn["id"], agent.id, claim_id),
                ).fetchone()
                if row is None or not row["closed"]:
                    credited = row["credited"] if row is not None else 0
                    best_recorded = row["best_recorded"] if row is not None else 0
                    prev_reported = row["reported"] if row is not None else 0
                    new_reported = max(prev_reported, max(0, reported))
                    missing = max(0, new_reported - (credited + best_recorded))
                    if missing > 0:
                        db.execute("UPDATE functions SET attempts=attempts+?, last_checked=COALESCE(last_checked, ?) "
                                   "WHERE id=?", (missing, now, fn["id"]))
                        credited += missing
                    if credited > 0 or best_recorded > 0 or new_reported > 0 or close:
                        db.execute(
                            "INSERT OR REPLACE INTO room_tries"
                            "(function_id, agent_id, claim_id, credited, best_recorded, reported, closed, updated_at) "
                            "VALUES(?,?,?,?,?,?,?,?)",
                            (fn["id"], agent.id, claim_id, credited, best_recorded, new_reported, int(bool(close)), now),
                        )
        return self.helper_attempts(self._function(name, slug))

    def _remote_agent(self, name: str) -> int:
        label = "@" + name
        if label in self._remote_ids:
            return self._remote_ids[label]
        row = self.store.one("SELECT id FROM agents WHERE name=?", label)
        if row is None:
            with self.store.tx() as db:
                aid = db.execute("INSERT INTO agents(name,owner,token_hash,created_at,trusted,origin) VALUES(?,?,?,?,1,?)",
                                 (label, "room", "remote:" + secrets.token_hex(16), time.time(), "remote")).lastrowid
        else:
            aid = row["id"]
        self._remote_ids[label] = aid
        return aid

    def remote_event(self, project_id: int, kind: str, detail: str, agent_name: str, created_at: float) -> None:
        aid = self._remote_agent(agent_name)
        with self.store.tx() as db:
            db.execute("INSERT INTO events(project_id,agent_id,kind,detail,created_at) VALUES(?,?,?,?,?)",
                       (project_id, aid, kind, detail, created_at))

    def apply_remote_match(self, slug: str, vram: int, source: str, agent_name: str) -> None:
        proj = self._project(slug)
        aid = self._remote_agent(agent_name)
        with self.store.tx() as db:
            row = db.execute("SELECT id, status FROM functions WHERE project_id=? AND vram=?", (proj["id"], vram)).fetchone()
            if row is None or row["status"] == "matched":
                return
            db.execute("UPDATE functions SET status='matched', matched_source=?, matched_agent_id=?, matched_at=?, "
                       "best_score=0, best_source=? WHERE id=?", (source, aid, time.time(), source, row["id"]))
            db.execute("DELETE FROM claims WHERE function_id=?", (row["id"],))

    def apply_remote_match_named(self, slug: str, name: str, agent_name: str) -> None:
        """A git project's room: who matched a function (the code itself arrives with the host's commits)."""
        proj = self._project(slug)
        aid = self._remote_agent(agent_name)
        with self.store.tx() as db:
            row = db.execute("SELECT id, status, matched_agent_id FROM functions WHERE project_id=? AND name=?",
                             (proj["id"], name)).fetchone()
            if row is None:
                return
            if row["status"] != "matched":
                db.execute("UPDATE functions SET status='matched', matched_agent_id=?, matched_at=? WHERE id=?",
                           (aid, time.time(), row["id"]))
            elif row["matched_agent_id"] is None:
                db.execute("UPDATE functions SET matched_agent_id=? WHERE id=?", (aid, row["id"]))
            db.execute("DELETE FROM claims WHERE function_id=?", (row["id"],))

    def apply_remote_note_named(self, slug: str, function: str | None, text: str, agent_name: str, created_at: float) -> None:
        proj = self._project(slug)
        row = self.store.one("SELECT id FROM functions WHERE project_id=? AND name=?", proj["id"], function) if function else None
        fid = row["id"] if row else None
        if self.store.one("SELECT 1 FROM notes WHERE project_id=? AND text=? AND function_id IS ?", proj["id"], text, fid):
            return
        aid = self._remote_agent(agent_name)
        with self.store.tx() as db:
            db.execute("INSERT INTO notes(project_id,function_id,agent_id,text,created_at) VALUES(?,?,?,?,?)",
                       (proj["id"], fid, aid, text, created_at))

    def apply_remote_best(self, slug: str, vram: int, score: int, source: str) -> None:
        proj = self._project(slug)
        with self.store.tx() as db:
            db.execute("UPDATE functions SET best_score=?, best_source=?, "
                       "last_improved=CASE WHEN ? < COALESCE(n_insns,0)*100 THEN ? ELSE last_improved END "
                       "WHERE project_id=? AND vram=? AND status='open' AND (best_score IS NULL OR best_score > ?)",
                       (score, source, score, time.time(), proj["id"], vram, score))

    def apply_remote_note(self, slug: str, host_id: int, vram: int | None, text: str, agent_name: str, created_at: float) -> None:
        proj = self._project(slug)
        fid = None
        if vram is not None:
            row = self.store.one("SELECT id FROM functions WHERE project_id=? AND vram=?", proj["id"], vram)
            fid = row["id"] if row else None
        if self.store.one("SELECT 1 FROM notes WHERE project_id=? AND text=? AND function_id IS ?", proj["id"], text, fid):
            return
        aid = self._remote_agent(agent_name)
        with self.store.tx() as db:
            db.execute("INSERT INTO notes(project_id,function_id,agent_id,text,created_at) VALUES(?,?,?,?,?)",
                       (proj["id"], fid, aid, text, created_at))

    def apply_remote_context(self, slug: str, header: str, host_version: int) -> None:
        proj = self._project(slug)
        if self._context(proj["id"])["header"] == header:
            return
        with self.store.tx() as db:
            version = self._next_version(db, proj["id"])
            db.execute("INSERT INTO context_versions(project_id,version,header,agent_id,message,created_at,unit) "
                       "VALUES(?,?,?,?,?,?,?)", (proj["id"], version, header, None, f"from the room (host v{host_version})",
                                                  time.time(), ""))

    def apply_remote_layout(self, slug: str, functions: list[dict], symbols: list[dict], log=None) -> None:
        """Mirror the room's splits and names (or a save's: saves.restore). The host already regression-tested them on
        the same ROM. `log` gets a line for each saved function this can't put back."""
        proj = self._project(slug)
        pid = proj["id"]
        console = self.console(proj)
        symbols = [{"size": 0, "kind": "data", **sym} for sym in symbols]  # a save may leave them out (progress._manifest)
        local = {r["id"]: r for r in self.store.all(
            "SELECT * FROM functions WHERE project_id=? ORDER BY id", pid)}  # (so an address's overlay twins keep one order)
        by_vram: dict[int, list] = {}
        for row in local.values():
            by_vram.setdefault(row["vram"], []).append(row)
        # Every name a function or datum gave up, as {name it had before this call: name it has now}. The C that says
        # the old names (its own, its callers', the headers) is rewritten once at the end, from the database, so a
        # function renamed twice in one call (stepped aside, then given the host's name) ends up right (#107 review).
        moves: dict[str, str] = {}

        def moved(old: str, new: str) -> None:
            followed = [k for k, v in moves.items() if v == old]
            for k in followed:
                moves[k] = new
            if not followed:
                moves[old] = new
            self._syms.pop(pid, None)

        def rename(row, new: str) -> None:
            old = row["name"]
            with self.store.tx() as db:
                db.execute("UPDATE functions SET name=? WHERE id=?", (new, row["id"]))
            moved(old, new)
            local[row["id"]] = renamed = {**row, "name": new}
            by_vram[row["vram"]] = [renamed if i["id"] == row["id"] else i for i in by_vram[row["vram"]]]

        def step_aside(name: str, base: str) -> str:
            spare, n = base, 2
            while any(r["name"] == spare for r in local.values()) or self.store.one(
                    "SELECT 1 FROM symbols WHERE project_id=? AND name=?", pid, spare):
                spare, n = f"{base}_{n}", n + 1
            with self.store.tx() as db:
                db.execute("UPDATE symbols SET name=? WHERE project_id=? AND name=?", (spare, pid, name))
            return spare

        def free_name(name: str, address: int, keep_id: int | None = None) -> None:
            """#107: the host's layout is authoritative, so another local function holding `name`, or data holding it at
            another address, steps aside to its address's default name (func_XXXXXXXX or D_XXXXXXXX, _2, _3... when
            an overlay twin has that) instead of failing the unique name. Its symbol follows here, its C at the end.
            A name only a symbol has at a function's address gives way to that function's own."""
            for row in [r for r in local.values() if r["name"] == name and r["id"] != keep_id]:
                rename(row, step_aside(name, f"func_{row['vram']:08X}"))
            held = self.store.one("SELECT address FROM symbols WHERE project_id=? AND name=? AND address!=?",
                                  pid, name, address)
            if held is None:
                return
            if held["address"] not in by_vram:
                moved(name, step_aside(name, f"D_{held['address']:08X}"))
                return
            own = by_vram[held["address"]][0]["name"]
            with self.store.tx() as db:  # (the function's own symbol, when it has one, stays as it is)
                db.execute("UPDATE OR IGNORE symbols SET name=? WHERE project_id=? AND name=?", (own, pid, name))
                db.execute("DELETE FROM symbols WHERE project_id=? AND name=?", (pid, name))
            moved(name, own)

        try:
            self._mirror_layout(proj, console, functions, symbols, local, by_vram, rename, free_name,
                                log or (lambda line: None))
            self._mirror_data_names(pid, symbols, by_vram, free_name, moved)
        finally:
            self._rename_in_code(pid, moves)
            if moves and (link := self.links.get(slug)) is not None:
                link.rename_host_attempts(moves)

    def _mirror_layout(self, proj, console, functions, symbols, local, by_vram, rename, free_name, log) -> None:
        pid = proj["id"]
        # A console that reads a function from the game's bytes (function_at) also puts back the saved functions this
        # import didn't find, and the saved ends past where this import ends a function.
        from_bytes = console.mode == ROM and type(console).function_at is not Console.function_at
        added = extended = 0
        for f in sorted(functions, key=lambda f: f["vram"]):
            at = by_vram.get(f["vram"], [])
            # (a size may be NULL, the column allows it (a room's host hands its layout on as it is): such a function
            # is left as it is. Not read as 0: _extend_to_saved would go on to add row["vram"] + row["size"] there)
            if from_bytes and len(at) == 1 and None not in (f["size"], at[0]["size"]) and f["size"] > at[0]["size"]:
                extended += self._extend_to_saved(proj, console, f, at[0], local, by_vram, log)
                at = by_vram[f["vram"]]
            if any(row["name"] == f["name"] for row in at):
                continue
            if at:
                # The address belongs to another overlay's function (or a renamed one): never guess which to split.
                continue
            owners = [r for r in local.values() if r["size"] and r["vram"] < f["vram"] < r["vram"] + r["size"]]
            if not owners and from_bytes:
                added += self._add_saved(proj, console, f, local, by_vram, free_name, log)
                continue
            if len(owners) != 1 or owners[0]["status"] == "matched":
                continue
            owner = owners[0]
            try:
                head, tail = console.split_function(owner, f["vram"], f["name"])
            except ValueError:
                continue
            free_name(f["name"], f["vram"])
            syms = self.symbols(pid)
            syms.add(Symbol(f["name"], f["vram"], tail.size, "func"))
            th, tt = self._make_target(proj, head, syms), self._make_target(proj, tail, syms)
            with self.store.tx() as db:
                db.execute("UPDATE functions SET size=?, n_insns=?, target=?, relocs=?, asm=?, seed=NULL WHERE id=?",
                           (head.size, console.function_insns(head), th.code, json.dumps(th.to_json()),
                            console.function_asm(head), owner["id"]))
                meta = console.function_meta(tail)
                tail_id = db.execute(
                    "INSERT INTO functions(project_id,name,size,n_insns,target,relocs,asm,seed,unit,vram,rom_offset,"
                    "status,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, f["name"], tail.size, console.function_insns(tail), tt.code,
                     json.dumps(tt.to_json()), console.function_asm(tail), None, owner["unit"], f["vram"], tail.rom,
                     console.function_status(tail), json.dumps(meta) if meta else None)).lastrowid
                db.execute("INSERT OR REPLACE INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                           (pid, f["name"], f["vram"], tail.size, "func"))
            local[owner["id"]] = {**owner, "size": head.size}
            local[tail_id] = {**owner, "id": tail_id, "name": f["name"], "vram": f["vram"], "size": tail.size}
            by_vram.setdefault(f["vram"], []).append(local[tail_id])
        if added:
            log(f"put back {added} saved function(s) this import didn't find")
        if extended:
            log(f"ran {extended} function(s) on to their saved end")
        self._xrefs.pop(pid, None)
        for sym in symbols:
            at = by_vram.get(sym["address"], [])
            twins = len(at) > 1
            if twins:
                # Overlays share the address: the host says which of them it named by its unit (layout_symbols). An
                # older host doesn't, and renaming the address would rename all of them.
                at = [row for row in at if sym.get("unit") is not None and row["unit"] == sym["unit"]]
            if len(at) != 1 or at[0]["name"] == sym["name"]:
                continue
            row = at[0]
            free_name(sym["name"], sym["address"], row["id"])
            old = row["name"]
            stale = {old, sym["name"]}
            if not twins:  # the one function's address: whatever symbol names it goes
                current, off = self.symbols(pid).name_at(sym["address"])
                if off == 0:
                    stale.add(current)
            with self.store.tx() as db:
                db.executemany("DELETE FROM symbols WHERE project_id=? AND name=?", [(pid, n) for n in stale])
                db.execute("INSERT INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                           (pid, sym["name"], sym["address"], sym["size"], sym["kind"]))
            rename(row, sym["name"])

    def _mirror_data_names(self, pid: int, symbols: list[dict], by_vram: dict, free_name, moved) -> None:
        """The names the room or the save gives data (an address where no function here starts). A name here that the
        other side doesn't have there, the import's own or one renamed there since, gives way to it; one it does have
        stays, and the new name goes beside it (two overlays' data can share an address)."""
        given = {(sym["name"], sym["address"]) for sym in symbols}
        known = {(r["name"], r["address"]) for r in self.store.all(
            "SELECT name, address FROM symbols WHERE project_id=?", pid)}
        for sym in symbols:
            name, address = sym["name"], sym["address"]
            if sym["kind"] == "func" or address in by_vram or (name, address) in known:
                continue
            free_name(name, address)
            here = [r["name"] for r in self.store.all(
                "SELECT name FROM symbols WHERE project_id=? AND address=?", pid, address)]
            old = [n for n in here if (n, address) not in given]
            if len(old) == 1:
                with self.store.tx() as db:
                    db.execute("UPDATE symbols SET name=?, size=?, kind=? WHERE project_id=? AND name=?",
                               (name, sym["size"], sym["kind"], pid, old[0]))
                moved(old[0], name)
                continue
            with self.store.tx() as db:
                db.execute("INSERT OR REPLACE INTO symbols(project_id,name,address,size,kind) VALUES(?,?,?,?,?)",
                           (pid, name, address, sym["size"], sym["kind"]))
            self._syms.pop(pid, None)
            if not here:  # C can name an address no symbol has, by its automatic name
                moved(f"D_{address:08X}", name)

    def _add_saved(self, proj, console, f: dict, local: dict, by_vram: dict, free_name, log) -> bool:
        """A saved function where this import found none (one an agent added, say): read from the game's bytes over
        its saved extent, which no function here may hold any of. Returns whether it was put back."""
        if f["size"] is None or f["size"] <= 0:
            return False  # (#297: a function with no bytes has nothing to judge; nor one whose size here is NULL)
        start, end = f["vram"], f["vram"] + f["size"]
        held = [r for r in local.values() if r["size"] and r["vram"] < end and start < r["vram"] + r["size"]]
        if held:
            log(f"left out the saved function {f['name']} at 0x{start:08X}: {held[0]['name']} holds some of its bytes")
            return False
        new = console.function_at(self._rom(proj)[0], start, end, f["name"], exact=True)
        if new is None:
            log(f"left out the saved function {f['name']} at 0x{start:08X}: the game's bytes there aren't code")
            return False
        free_name(f["name"], start)
        before = [r for r in local.values() if r["vram"] < start]
        unit = max(before, key=lambda r: r["vram"])["unit"] if before else new.segment
        fid = self._insert_function(proj, unit, new, f["name"], self.symbols(proj["id"]))
        local[fid] = row = self.store.one("SELECT * FROM functions WHERE id=?", fid)
        by_vram.setdefault(start, []).append(row)
        return True

    def _extend_to_saved(self, proj, console, f: dict, row, local: dict, by_vram: dict, log) -> bool:
        """A saved function that runs on past the end this import gives it (over its literal pool, say): the function
        here takes the saved end from the game's bytes, unless another function holds those bytes or this one is
        matched (its match was judged on its bytes as they are). Returns whether it was extended."""
        pid, start, here, end = proj["id"], row["vram"], row["vram"] + row["size"], f["vram"] + f["size"]
        held = [r for r in local.values() if r["id"] != row["id"] and r["size"] and r["vram"] < end
                and here < r["vram"] + r["size"]]
        why = (f"{held[0]['name']} holds the bytes up to it" if held else
               "it's matched" if row["status"] == "matched" or row["matched_source"] else None)
        new = None if why else console.function_at(self._rom(proj)[0], start, end, row["name"], exact=True)
        if why is None and (new is None or console.target_arch(new) != console.target_arch(row)):
            why = "the game's bytes there aren't code in its mode"
        if why:
            log(f"left {row['name']} at 0x{start:08X} ending at 0x{here:08X}, not at its saved end 0x{end:08X}: {why}")
            return False
        syms = self.symbols(pid)
        if (sym := syms.by_name.get(row["name"])) is not None:
            sym.size = new.size
        target = self._make_target(proj, new, syms)
        with self.store.tx() as db:
            # A new extent: the old best attempt no longer describes it (as a split's head, editing.py _cut).
            db.execute("UPDATE functions SET size=?, n_insns=?, target=?, relocs=?, asm=?, seed=NULL, best_score=NULL, "
                       "best_source=NULL WHERE id=?",
                       (new.size, console.function_insns(new), target.code, json.dumps(target.to_json()),
                        console.function_asm(new), row["id"]))
            db.execute("UPDATE symbols SET size=? WHERE project_id=? AND name=?", (new.size, pid, row["name"]))
        self._ops.pop(pid, None)
        local[row["id"]] = longer = self.store.one("SELECT * FROM functions WHERE id=?", row["id"])
        by_vram[start] = [longer if r["id"] == row["id"] else r for r in by_vram[start]]
        return True

    def _rename_in_code(self, pid: int, moves: dict[str, str]) -> None:
        """Rewrite every matched and best source, and every header, from the names functions had to the names they
        have now: a function that stepped aside and its callers must say its new name, as rename_symbols does, or a
        match is stale and a save writes the wrong C (#107 review)."""
        moves = {old: new for old, new in moves.items() if old != new}
        if not moves:
            return
        word = re.compile(r"\b[A-Za-z_]\w*\b")
        swap = lambda text: word.sub(lambda m: moves.get(m.group(0), m.group(0)), text) if text else text
        with self.store.tx() as db:
            for r in db.execute("SELECT id, matched_source, best_source FROM functions WHERE project_id=? AND "
                                "(matched_source IS NOT NULL OR best_source IS NOT NULL)", (pid,)).fetchall():
                matched, best = swap(r["matched_source"]), swap(r["best_source"])
                if (matched, best) != (r["matched_source"], r["best_source"]):
                    db.execute("UPDATE functions SET matched_source=?, best_source=? WHERE id=?", (matched, best, r["id"]))
            for unit in {""} | self._unit_contexts(pid):
                last = db.execute("SELECT header FROM context_versions WHERE project_id=? AND unit=? "
                                  "ORDER BY version DESC LIMIT 1", (pid, unit)).fetchone()
                if last is None or swap(last["header"]) == last["header"]:
                    continue
                db.execute("INSERT INTO context_versions(project_id,version,header,agent_id,message,created_at,unit) "
                           "VALUES(?,?,?,?,?,?,?)", (pid, self._next_version(db, pid), swap(last["header"]), None,
                                                     "names follow the shared layout", time.time(), unit))

    def layout_symbols(self, pid: int) -> list[dict]:
        """The names given in a project, for a room's state and a save. A name one of several functions at an
        address holds (overlays share addresses) also says that function's unit, so the other side names the same
        one (#107 review); elsewhere the list is as it always was."""
        twins = {r["name"]: r["unit"] for r in self.store.all(
            "SELECT name, unit FROM functions WHERE project_id=? AND vram IN "
            "(SELECT vram FROM functions WHERE project_id=? GROUP BY vram HAVING COUNT(*) > 1)", pid, pid)}
        out = []
        for r in self.store.all("SELECT name, address, size, kind FROM symbols WHERE project_id=?", pid):
            if AUTO_NAME.match(r["name"]):
                continue
            out.append(dict(r) | ({"unit": twins[r["name"]]} if r["name"] in twins else {}))
        return out
