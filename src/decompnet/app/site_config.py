"""Live advisory config from decompdecomp.xyz (/api/app-config) and on-demand community catalog (/api/projects).

Lets maintainers publish optional announcement banners, release highlights ("What's new"), deliberate console status
overrides/notes, and verified open-source mirror URLs without waiting for an app release.

Safety and offline rules:
- Strictly non-blocking: refreshed from life.watch_updates() when "Look for updates" is enabled; reads always come
  from the in-memory / on-disk cache and return {} when offline or disabled (DECOMP_SITE_CONFIG=off).
- Strictly advisory: never installs code, never bypasses proprietary compiler consent, and never relaxes SHA-256
  verification (toolchains.py verifies every downloaded mirror archive against its local pinned sha256).
- Only https:// URLs are accepted for announcement links, release links, community repos, and mirrors.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .. import __version__, toolchains

DEFAULT_URL = "https://decompdecomp.xyz/api/app-config"
DEFAULT_PROJECTS_URL = "https://decompdecomp.xyz/api/projects"
TTL = 3600  # refresh at most once an hour unless asked explicitly
TIMEOUT = 6  # short timeout so a slow network never stalls anything
SCHEMA_VERSION = 1

VALID_STATUSES = frozenset({"recommended", "supported", "beta", "new"})
VALID_STATUS_KINDS = frozenset({"rec", "beta", "new"})
VALID_TONES = frozenset({"highlight", "info", "warning"})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

_LOCK = threading.Lock()
_CACHE: dict | None = None
_CACHE_PATH: Path | None = None
_FETCHED_AT: float = 0.0
_REFRESHING: bool = False


def enabled() -> bool:
    """Whether fetching live config is allowed. Off in tests (tests/conftest.py) and when DECOMP_SITE_CONFIG=off."""
    flag = os.environ.get("DECOMP_SITE_CONFIG", "").strip().lower()
    if flag in ("0", "off", "false", "no"):
        return False
    return bool(config_url())


def config_url() -> str:
    """The JSON feed URL to read (override with DECOMP_SITE_CONFIG_URL; empty disables fetching)."""
    raw = os.environ.get("DECOMP_SITE_CONFIG_URL", DEFAULT_URL).strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https" or not parsed.netloc:
        return ""
    return raw


def projects_url() -> str:
    """The public community showcase URL (override with DECOMP_SITE_PROJECTS_URL)."""
    raw = os.environ.get("DECOMP_SITE_PROJECTS_URL", DEFAULT_PROJECTS_URL).strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https" or not parsed.netloc:
        return ""
    return raw


def cache_file() -> Path:
    """Where the last good response lives on disk (outside uv's tool venv, beside install.json)."""
    return toolchains.data_dir() / "site_config.json"


def reset_cache() -> None:
    """Clear the in-memory cache (for tests switching DECOMP_HOME / DECOMPNET_DATA)."""
    global _CACHE, _CACHE_PATH, _FETCHED_AT, _REFRESHING
    with _LOCK:
        _CACHE = None
        _CACHE_PATH = None
        _FETCHED_AT = 0.0
        _REFRESHING = False


def _safe_https_url(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 512:
        return None
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    return text


def _sanitize(raw: object) -> dict | None:
    """Validate and trim a raw JSON response from /api/app-config. Returns None if unusable."""
    if not isinstance(raw, dict):
        return None
    if raw.get("schema_version") != SCHEMA_VERSION:
        return None

    platforms: dict[str, dict] = {}
    raw_platforms = raw.get("platforms")
    if isinstance(raw_platforms, dict):
        for pid, entry in raw_platforms.items():
            if not isinstance(pid, str) or not isinstance(entry, dict):
                continue
            key = pid.strip().lower()
            if not key or len(key) > 32:
                continue
            status = str(entry.get("status") or "").strip().lower()
            kind = str(entry.get("status_kind") or "").strip().lower()
            label = str(entry.get("status_label") or "").strip()[:40]
            note = str(entry.get("note") or "").strip()[:240]
            if status not in VALID_STATUSES:
                status = "recommended" if label.lower() == "recommended" else (
                    "new" if kind == "new" else ("beta" if kind == "beta" else "supported")
                )
            if kind not in VALID_STATUS_KINDS:
                kind = "new" if status == "new" else ("beta" if status == "beta" else "rec")
            if not label:
                label = status.capitalize()
            platforms[key] = {
                "status": status,
                "status_kind": kind,
                "status_label": label,
                "note": note,
            }

    announcement: dict | None = None
    raw_ann = raw.get("announcement")
    if isinstance(raw_ann, dict):
        msg = str(raw_ann.get("message") or "").strip()[:280]
        if msg:
            ann_id = raw_ann.get("id")
            tone = str(raw_ann.get("tone") or "highlight").strip().lower()
            if tone not in VALID_TONES:
                tone = "highlight"
            link_url = _safe_https_url(raw_ann.get("link_url"))
            link_label = str(raw_ann.get("link_label") or "").strip()[:48] or None
            announcement = {
                "id": int(ann_id) if isinstance(ann_id, int) else 0,
                "message": msg,
                "link_label": link_label if link_url else None,
                "link_url": link_url,
                "tone": tone,
            }

    latest_update: dict | None = None
    raw_upd = raw.get("latest_update")
    if isinstance(raw_upd, dict):
        title = str(raw_upd.get("title") or "").strip()[:140]
        url = _safe_https_url(raw_upd.get("url"))
        raw_notes = raw_upd.get("notes")
        notes = [
            str(n).strip()[:140]
            for n in (raw_notes if isinstance(raw_notes, list) else [])
            if isinstance(n, str) and n.strip()
        ][:6]
        version = str(raw_upd.get("version") or "").strip().lstrip("vV")[:40]
        if title and (notes or url):
            latest_update = {
                "title": title,
                "version": version,
                "notes": notes,
                "url": url,
            }

    mirrors: list[dict] = []
    raw_mirrors = raw.get("mirrors")
    if isinstance(raw_mirrors, list):
        for item in raw_mirrors[:200]:
            if not isinstance(item, dict):
                continue
            url = _safe_https_url(item.get("url"))
            sha = str(item.get("sha256") or "").strip().lower()
            if not url or not _HEX64.match(sha):
                continue
            mirrors.append({"url": url, "sha256": sha})

    mirror_base = _safe_https_url(raw.get("mirror_base_url"))

    return {
        "schema_version": SCHEMA_VERSION,
        "mirror_base_url": mirror_base.rstrip("/") if mirror_base else None,
        "platforms": platforms,
        "announcement": announcement,
        "latest_update": latest_update,
        "mirrors": mirrors,
    }


def _read_disk(path: Path) -> tuple[dict, float]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        fetched_at = float(raw.get("_fetched_at", 0.0)) if isinstance(raw, dict) else 0.0
        clean = _sanitize(raw)
        if clean is not None:
            return clean, fetched_at
    except (OSError, ValueError, TypeError):
        pass
    return {}, 0.0


def _write_disk(path: Path, data: dict, fetched_at: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    payload = {**data, "_fetched_at": fetched_at}
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _is_fresh(now: float, fetched_at: float) -> bool:
    """Fresh only when fetched in the past within TTL: a future clock jump never blocks refreshes."""
    age = now - fetched_at
    return 0.0 <= age < TTL


def load() -> dict:
    """Return the cached live config immediately without performing network I/O."""
    global _CACHE, _CACHE_PATH, _FETCHED_AT
    if not enabled():
        return {}
    path = cache_file()
    with _LOCK:
        if _CACHE is not None and _CACHE_PATH == path:
            return _CACHE
        data, fetched_at = _read_disk(path)
        _CACHE = data
        _CACHE_PATH = path
        _FETCHED_AT = fetched_at
        return data


def _fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"decompdecomp/{__version__} (site-config)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=toolchains._tls()) as resp:
        return resp.read(512 * 1024)  # cap at 512 KiB


def refresh(force: bool = False) -> dict:
    """Fetch fresh config when stale (or forced), atomically caching it on disk. Never raises."""
    global _CACHE, _CACHE_PATH, _FETCHED_AT
    if not enabled():
        return {}
    url = config_url()
    if not url:
        return {}

    cached = load()
    now = time.time()
    with _LOCK:
        if not force and _CACHE and _is_fresh(now, _FETCHED_AT):
            return _CACHE

    try:
        raw = json.loads(_fetch_bytes(url).decode("utf-8", "replace"))
        clean = _sanitize(raw)
        if clean is None:
            raise ValueError("site config payload did not match schema v1")
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
        return cached

    path = cache_file()
    try:
        _write_disk(path, clean, now)
    except OSError:
        pass
    with _LOCK:
        _CACHE = clean
        _CACHE_PATH = path
        _FETCHED_AT = now
    return clean


def refresh_async(force: bool = False) -> None:
    """Trigger a background refresh if enabled and stale (or forced). At most one thread runs at a time."""
    global _REFRESHING
    if not enabled():
        return
    load()
    with _LOCK:
        if _REFRESHING:
            return
        if not force and _CACHE and _is_fresh(time.time(), _FETCHED_AT):
            return
        _REFRESHING = True

    def _run() -> None:
        global _REFRESHING
        try:
            refresh(force=force)
        finally:
            with _LOCK:
                _REFRESHING = False

    threading.Thread(target=_run, daemon=True, name="site-config-refresh").start()


def _default_label_and_kind(status: str) -> tuple[str, str]:
    if status == "recommended":
        return "Recommended", "rec"
    if status == "supported":
        return "Supported", "rec"
    if status == "new":
        return "New", "new"
    if status == "beta":
        return "Beta", "beta"
    return "", ""


def apply_console_overrides(described: dict) -> dict:
    """Overlay live console status badge and note from site_config onto a Console.describe() dict.

    Never mutates the input dict and never promotes a public-only console (mode == '') into a startable status.
    """
    out = dict(described)
    base_status = str(out.get("status") or "")
    label, kind = _default_label_and_kind(base_status)
    out.setdefault("status_label", label)
    out.setdefault("status_kind", kind)
    out.setdefault("status_note", "")

    if not out.get("mode"):
        return out

    cfg = load()
    platforms = cfg.get("platforms")
    if not isinstance(platforms, dict) or not platforms:
        return out

    match = None
    for key in (out.get("id"), *(out.get("aliases") or ())):
        if isinstance(key, str) and key.lower() in platforms:
            match = platforms[key.lower()]
            break
    if not isinstance(match, dict):
        return out

    out["status"] = match["status"]
    out["status_label"] = match["status_label"]
    out["status_kind"] = match["status_kind"]
    out["status_note"] = match.get("note", "")
    return out


def announcement() -> dict | None:
    """Return the active site announcement if cached, else None."""
    ann = load().get("announcement")
    return dict(ann) if isinstance(ann, dict) else None


def latest_update() -> dict | None:
    """Return the latest published release highlight from site_config if cached, else None."""
    upd = load().get("latest_update")
    return dict(upd) if isinstance(upd, dict) else None


def mirror_base_url() -> str | None:
    """Optional live primary mirror base URL from site_config (https:// only)."""
    val = load().get("mirror_base_url")
    return val if isinstance(val, str) and val.startswith("https://") else None


def extra_mirrors(sha256: str) -> list[str]:
    """Extra https:// mirror URLs advertised by site_config for an exact pinned sha256."""
    digest = (sha256 or "").strip().lower()
    if not _HEX64.match(digest):
        return []
    mirrors = load().get("mirrors")
    if not isinstance(mirrors, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in mirrors:
        if not isinstance(item, dict):
            continue
        if (item.get("sha256") or "").lower() != digest:
            continue
        url = item.get("url")
        if isinstance(url, str) and url.startswith("https://") and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def fetch_community_projects() -> list[dict]:
    """On-demand read of approved community decomp repositories from decompdecomp.xyz/api/projects."""
    url = projects_url()
    if not url:
        return []
    raw = json.loads(_fetch_bytes(url).decode("utf-8", "replace"))
    items = raw.get("projects") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for item in items[:200]:
        if not isinstance(item, dict):
            continue
        repo_url = _safe_https_url(item.get("repo_url"))
        title = str(item.get("title") or "").strip()[:120]
        if not repo_url or not title:
            continue
        pct = item.get("match_percent")
        out.append({
            "slug": str(item.get("slug") or "").strip()[:80],
            "title": title,
            "platform": str(item.get("platform") or "").strip().lower()[:32],
            "platform_name": str(item.get("platform_name") or "").strip()[:60],
            "repo_url": repo_url,
            "description": str(item.get("description") or "").strip()[:280],
            "match_percent": round(float(pct), 2) if isinstance(pct, (int, float)) else None,
            "status": str(item.get("status") or "active").strip()[:24],
            "url": _safe_https_url(item.get("url")),
        })
    return out
