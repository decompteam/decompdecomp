"""Live config from decompdecomp.xyz (/api/app-config), community showcase (/api/projects), and site/consoles.json.

All tests are strictly offline: network fetches are stubbed and cache files live in tmp_path.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import time
import urllib.error
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from decompnet import __version__, consoles, toolchains
from decompnet.app import engine, server, site_config, updates, window


@pytest.fixture(autouse=True)
def isolated_site_config(tmp_path, monkeypatch):
    monkeypatch.setenv("DECOMP_SITE_CONFIG", "on")
    monkeypatch.delenv("DECOMP_SITE_CONFIG_URL", raising=False)
    monkeypatch.delenv("DECOMP_SITE_PROJECTS_URL", raising=False)
    monkeypatch.setattr(site_config, "cache_file", lambda: tmp_path / "site_config.json")
    site_config.reset_cache()
    yield tmp_path / "site_config.json"
    site_config.reset_cache()


def _sample_payload(**overrides) -> dict:
    sha = hashlib.sha256(b"open-source-archive").hexdigest()
    newer = ".".join(str(x + (1 if i == 2 else 0)) for i, x in enumerate(updates.version_key(__version__)[:3]))
    base = {
        "schema_version": 1,
        "mirror_base_url": "https://mirror2.decompdecomp.xyz",
        "platforms": {
            "ps": {
                "status": "supported",
                "status_kind": "rec",
                "status_label": "Supported",
                "note": "PSY-Q compilers verified.",
            },
            "ps4": {
                "status": "new",
                "status_kind": "new",
                "status_label": "New",
                "note": "Linux x86-64 only.",
            },
            "3ds": {
                "status": "supported",
                "status_kind": "rec",
                "status_label": "Supported",
                "note": "Should not promote public-only console.",
            },
        },
        "announcement": {
            "id": 7,
            "message": "New release is out.",
            "link_label": "Release notes",
            "link_url": "https://decompdecomp.xyz/releases",
            "tone": "highlight",
        },
        "latest_update": {
            "title": "New release highlights",
            "version": newer,
            "notes": ["Faster PC compiles", "PSP on macOS"],
            "url": "https://decompdecomp.xyz/updates/new-release",
        },
        "mirrors": [
            {
                "url": "https://alt-mirror.decompdecomp.xyz/wibo.tar.gz",
                "sha256": sha,
            },
            {
                "url": "http://insecure.example/wibo.tar.gz",
                "sha256": sha,
            },
        ],
    }
    base.update(overrides)
    return base


def test_disabled_env_returns_empty_and_skips_fetch(monkeypatch):
    monkeypatch.setenv("DECOMP_SITE_CONFIG", "off")
    called = []
    monkeypatch.setattr(site_config, "_fetch_bytes", lambda url: called.append(url) or b"{}")
    assert site_config.refresh(force=True) == {}
    assert site_config.load() == {}
    assert called == []


def test_sanitize_rejects_bad_schema_and_unsafe_urls():
    assert site_config._sanitize({"schema_version": 99}) is None
    assert site_config._sanitize("not-a-dict") is None

    clean = site_config._sanitize({
        "schema_version": 1,
        "mirror_base_url": "http://insecure.example",
        "announcement": {
            "id": 3,
            "message": "Hello",
            "link_label": "Click",
            "link_url": "javascript:alert(1)",
            "tone": "unknown-tone",
        },
        "latest_update": {
            "title": "Update",
            "version": "1.0.99",
            "notes": ["Note 1"],
            "url": "http://bad.example/u",
        },
        "mirrors": [
            {"url": "file:///etc/passwd", "sha256": "a" * 64},
            {"url": "https://files.decompdecomp.xyz/a.tgz", "sha256": "not-hex"},
        ],
    })
    assert clean is not None
    assert clean["mirror_base_url"] is None
    assert clean["announcement"]["link_url"] is None
    assert clean["announcement"]["link_label"] is None
    assert clean["announcement"]["tone"] == "highlight"
    assert clean["latest_update"]["url"] is None
    assert clean["mirrors"] == []


def test_refresh_caches_survives_http_exceptions_and_ignores_future_clock(isolated_site_config, monkeypatch):
    payload = _sample_payload()
    fetches = []

    def fake_fetch(url: str) -> bytes:
        fetches.append(url)
        return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(site_config, "_fetch_bytes", fake_fetch)
    data = site_config.refresh()
    assert len(fetches) == 1
    assert isolated_site_config.is_file()
    assert data["announcement"]["id"] == 7

    # Second call within TTL uses cache without fetching.
    assert site_config.refresh()["announcement"]["id"] == 7
    assert len(fetches) == 1

    # IncompleteRead (http.client.HTTPException) must never escape refresh().
    def truncated(url: str) -> bytes:
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(site_config, "_fetch_bytes", truncated)
    still = site_config.refresh(force=True)
    assert still["announcement"]["id"] == 7

    # A future _fetched_at timestamp on disk must not block refreshing.
    on_disk = json.loads(isolated_site_config.read_text(encoding="utf-8"))
    on_disk["_fetched_at"] = time.time() + 86400
    isolated_site_config.write_text(json.dumps(on_disk), encoding="utf-8")
    site_config.reset_cache()
    monkeypatch.setattr(site_config, "_fetch_bytes", fake_fetch)
    site_config.refresh()
    assert len(fetches) == 2


def test_apply_console_overrides_matches_ps_and_preserves_public(monkeypatch):
    payload = _sample_payload()
    monkeypatch.setattr(site_config, "_fetch_bytes", lambda url: json.dumps(payload).encode("utf-8"))
    site_config.refresh(force=True)

    ps_raw = consoles.get("ps").describe()
    ps_copy = dict(ps_raw)
    ps = site_config.apply_console_overrides(ps_raw)
    assert ps_raw == ps_copy  # never mutates caller's dict
    assert ps["status"] == "supported"
    assert ps["status_label"] == "Supported"
    assert ps["status_kind"] == "rec"
    assert ps["status_note"] == "PSY-Q compilers verified."

    ps4 = site_config.apply_console_overrides(consoles.get("ps4").describe())
    assert ps4["status"] == "new"
    assert ps4["status_label"] == "New"

    # Untouched console keeps its built-in status.
    n64 = site_config.apply_console_overrides(consoles.get("n64").describe())
    assert n64["status"] == consoles.RECOMMENDED

    # Public-only console (mode == "") is never promoted by site overrides.
    n3ds = site_config.apply_console_overrides(consoles.get("3ds").describe())
    assert n3ds["status"] == consoles.PUBLIC
    assert n3ds["status_note"] == ""


def test_release_check_uses_matching_latest_update_notes(monkeypatch):
    payload = _sample_payload()
    newer = payload["latest_update"]["version"]
    monkeypatch.setattr(site_config, "_fetch_bytes", lambda url: json.dumps(payload).encode("utf-8"))
    site_config.refresh(force=True)
    monkeypatch.setattr(updates, "_get", lambda url, timeout=15: f'VERSION="{newer}"\n'.encode())

    found = updates._check_release({"repo": updates.REPO, "version": __version__})
    assert found["available"] is True
    assert found["notes"] == ["Faster PC compiles", "PSP on macOS"]
    assert found["link"] == "https://decompdecomp.xyz/updates/new-release"


def test_toolchains_uses_live_mirrors_and_respects_whitespace_disable(tmp_path, monkeypatch):
    blob = b"open-source-archive"
    sha = hashlib.sha256(blob).hexdigest()
    payload = _sample_payload()
    monkeypatch.setattr(site_config, "_fetch_bytes", lambda url: json.dumps(payload).encode("utf-8"))
    site_config.refresh(force=True)

    monkeypatch.delenv("DECOMPNET_MIRROR_URL", raising=False)
    tried: list[str] = []

    def fake_download(url: str, dest: Path, log) -> None:
        tried.append(url)
        if url.startswith("https://mirror2.decompdecomp.xyz/"):
            raise urllib.error.URLError("primary down")
        dest.write_bytes(blob)

    monkeypatch.setattr(toolchains, "_download", fake_download)
    out = tmp_path / "wibo.tar.gz"
    toolchains._download_with_mirror("https://upstream.example/wibo.tar.gz", out, lambda _: None, sha256=sha)
    assert out.read_bytes() == blob
    assert tried == [
        f"https://mirror2.decompdecomp.xyz/toolchains/sha256/{sha}/wibo.tar.gz",
        "https://alt-mirror.decompdecomp.xyz/wibo.tar.gz",
    ]

    # Proprietary toolchains NEVER use mirrors.
    tried.clear()
    out_prop = tmp_path / "prop.tar.gz"
    toolchains._download_with_mirror(
        "https://upstream.example/prop.tar.gz", out_prop, lambda _: None, sha256=sha, proprietary=True,
    )
    assert tried == ["https://upstream.example/prop.tar.gz"]

    # Whitespace-only DECOMPNET_MIRROR_URL disables both primary and extra mirrors.
    tried.clear()
    monkeypatch.setenv("DECOMPNET_MIRROR_URL", "   ")
    out_nomirror = tmp_path / "nomirror.tar.gz"
    toolchains._download_with_mirror("https://upstream.example/wibo.tar.gz", out_nomirror, lambda _: None, sha256=sha)
    assert tried == ["https://upstream.example/wibo.tar.gz"]


def test_site_manifest_covers_all_consoles_and_matches_checked_in_file():
    manifest = consoles.site_manifest()
    assert manifest["schema_version"] == 1
    ids = [c["id"] for c in manifest["consoles"]]
    assert ids == [c.id for c in consoles.CONSOLES]
    for c in manifest["consoles"]:
        for comp in c["compilers"]:
            assert "own-" not in comp["id"]

    manifest_file = Path(__file__).resolve().parent.parent / "site" / "consoles.json"
    assert manifest_file.is_file(), "site/consoles.json must be kept up to date via `python -m decompnet.consoles --write`"
    assert json.loads(manifest_file.read_text(encoding="utf-8")) == manifest


def test_api_state_and_community_projects_route(tmp_path, monkeypatch):
    payload = _sample_payload()
    projects_payload = {
        "schema_version": 1,
        "projects": [
            {
                "slug": "demo-n64",
                "title": "Demo 64",
                "platform": "n64",
                "platform_name": "Nintendo 64",
                "repo_url": "https://github.com/decompteam/demo-n64",
                "description": "Test project",
                "match_percent": 42.5,
                "status": "active",
                "url": "https://decompdecomp.xyz/projects/demo-n64",
            },
            {
                "slug": "bad",
                "title": "Bad URL",
                "repo_url": "http://insecure.example/repo",
            },
        ],
    }

    def fake_fetch(url: str) -> bytes:
        if url.endswith("/api/projects"):
            return json.dumps(projects_payload).encode("utf-8")
        return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(site_config, "_fetch_bytes", fake_fetch)
    site_config.refresh(force=True)

    home = tmp_path / "home"
    home.mkdir()
    net = engine.RomNetwork(home / "app.db", home)
    secret = "test-secret"
    mcp, manager, security, _quit = server.build(net, home, 6474, secret)
    app = mcp.streamable_http_app(transport_security=security, host="127.0.0.1")
    headers = {"User-Agent": f"{window.TOKEN_AGENT}{secret}", "X-Decomp": "1"}

    try:
        with TestClient(app, base_url="http://127.0.0.1:6474", headers=headers) as client:
            st = client.get("/api/state").json()
            assert st["site_announcement"]["message"] == "New release is out."
            ps = next(c for c in st["consoles"] if c["id"] == "ps")
            assert ps["status"] == "supported"
            assert ps["status_label"] == "Supported"
            assert ps["status_note"] == "PSY-Q compilers verified."

            cp = client.get("/api/community-projects")
            assert cp.status_code == 200
            body = cp.json()
            assert body["error"] is None
            assert len(body["projects"]) == 1
            assert body["projects"][0]["repo_url"] == "https://github.com/decompteam/demo-n64"
            assert body["projects"][0]["match_percent"] == 42.5
    finally:
        manager.shutdown()
