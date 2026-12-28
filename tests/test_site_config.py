"""Live config from decompdecomp.xyz (/api/app-config) and the site/consoles.json manifest.

All tests are strictly offline: network fetches are stubbed and cache files live in tmp_path.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from decompnet import consoles, toolchains
from decompnet.app import engine, server, site_config, window


@pytest.fixture(autouse=True)
def isolated_site_config(tmp_path, monkeypatch):
    monkeypatch.setenv("DECOMP_SITE_CONFIG", "on")
    monkeypatch.delenv("DECOMP_SITE_CONFIG_URL", raising=False)
    monkeypatch.setattr(site_config, "cache_file", lambda: tmp_path / "site_config.json")
    site_config.reset_cache()
    yield tmp_path / "site_config.json"
    site_config.reset_cache()


def _sample_payload(**overrides) -> dict:
    sha = hashlib.sha256(b"open-source-archive").hexdigest()
    base = {
        "schema_version": 1,
        "updated_at": "2026-12-28T13:00:00Z",
        "site_url": "https://decompdecomp.xyz",
        "mirror_base_url": "https://mirror2.decompdecomp.xyz",
        "platforms": {
            "ps2": {
                "id": "ps2",
                "name": "PlayStation 2",
                "status": "supported",
                "status_kind": "rec",
                "status_label": "Supported",
                "note": "EE-GCC and CodeWarrior compilers verified.",
                "visible": True,
            },
            "ps4": {
                "id": "ps4",
                "name": "PlayStation 4",
                "status": "new",
                "status_kind": "new",
                "status_label": "New",
                "note": "Linux x86-64 only.",
                "visible": True,
            },
            "3ds": {
                "id": "3ds",
                "name": "Nintendo 3DS",
                "status": "supported",
                "status_kind": "rec",
                "status_label": "Supported",
                "note": "Should not promote public-only console.",
                "visible": True,
            },
        },
        "announcement": {
            "id": 7,
            "message": "New release 1.0.12 is out.",
            "link_label": "Release notes",
            "link_url": "https://decompdecomp.xyz/releases",
            "tone": "highlight",
        },
        "mirrors": [
            {
                "name": "wibo",
                "category": "tool",
                "url": "https://alt-mirror.decompdecomp.xyz/wibo.tar.gz",
                "sha256": sha,
                "license": "MIT",
                "notes": "secondary mirror",
            },
            {
                "name": "bad-http-mirror",
                "category": "tool",
                "url": "http://insecure.example/wibo.tar.gz",
                "sha256": sha,
                "license": "MIT",
                "notes": "rejected because not https",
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
        "updated_at": "2026-12-28T13:00:00Z",
        "mirror_base_url": "http://insecure.example",
        "announcement": {
            "id": 3,
            "message": "Hello",
            "link_label": "Click",
            "link_url": "javascript:alert(1)",
            "tone": "unknown-tone",
        },
        "mirrors": [
            {"name": "bad", "url": "file:///etc/passwd", "sha256": "a" * 64},
            {"name": "bad-sha", "url": "https://files.decompdecomp.xyz/a.tgz", "sha256": "not-hex"},
        ],
    })
    assert clean is not None
    assert clean["mirror_base_url"] is None
    assert clean["announcement"]["link_url"] is None
    assert clean["announcement"]["link_label"] is None
    assert clean["announcement"]["tone"] == "highlight"
    assert len(clean["mirrors"]) == 1
    assert clean["mirrors"][0]["sha256"] is None


def test_refresh_caches_on_disk_and_survives_offline_errors(isolated_site_config, monkeypatch):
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

    # Offline forced refresh keeps previous cached data and records the diagnostic error.
    def offline(url: str) -> bytes:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(site_config, "_fetch_bytes", offline)
    still = site_config.refresh(force=True)
    assert still["announcement"]["id"] == 7
    assert "offline" in site_config.last_error()

    # Cold reload from disk works after process restart.
    site_config.reset_cache()
    assert site_config.load()["announcement"]["id"] == 7


def test_apply_console_overrides_updates_startable_and_preserves_public(monkeypatch):
    payload = _sample_payload()
    monkeypatch.setattr(site_config, "_fetch_bytes", lambda url: json.dumps(payload).encode("utf-8"))
    site_config.refresh(force=True)

    ps2_raw = consoles.get("ps2").describe()
    ps2_copy = dict(ps2_raw)
    ps2 = site_config.apply_console_overrides(ps2_raw)
    assert ps2_raw == ps2_copy  # never mutates caller's dict
    assert ps2["status"] == "supported"
    assert ps2["status_label"] == "Supported"
    assert ps2["status_kind"] == "rec"
    assert ps2["status_note"] == "EE-GCC and CodeWarrior compilers verified."

    ps4 = site_config.apply_console_overrides(consoles.get("ps4").describe())
    assert ps4["status"] == "new"
    assert ps4["status_label"] == "New"

    # Public-only console (mode == "") is never promoted by site overrides.
    n3ds = site_config.apply_console_overrides(consoles.get("3ds").describe())
    assert n3ds["status"] == consoles.PUBLIC
    assert n3ds["status_note"] == ""


def test_toolchains_uses_live_mirror_base_and_extra_mirrors_only_for_open_source(tmp_path, monkeypatch):
    blob = b"open-source-archive"
    sha = hashlib.sha256(blob).hexdigest()
    payload = _sample_payload()
    monkeypatch.setattr(site_config, "_fetch_bytes", lambda url: json.dumps(payload).encode("utf-8"))
    site_config.refresh(force=True)

    monkeypatch.delenv("DECOMPNET_MIRROR_URL", raising=False)
    # Primary mirror fails -> falls back to extra https mirror from site_config -> checksum passes!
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

    # Proprietary toolchains NEVER use mirrors (neither primary nor extra).
    tried.clear()
    out_prop = tmp_path / "prop.tar.gz"
    toolchains._download_with_mirror(
        "https://upstream.example/prop.tar.gz", out_prop, lambda _: None, sha256=sha, proprietary=True,
    )
    assert tried == ["https://upstream.example/prop.tar.gz"]

    # Explicit DECOMPNET_MIRROR_URL="" disables all mirrors.
    tried.clear()
    monkeypatch.setenv("DECOMPNET_MIRROR_URL", "")
    out_nomirror = tmp_path / "nomirror.tar.gz"
    toolchains._download_with_mirror("https://upstream.example/wibo.tar.gz", out_nomirror, lambda _: None, sha256=sha)
    assert tried == ["https://upstream.example/wibo.tar.gz"]


def test_site_manifest_covers_all_consoles_and_matches_checked_in_file():
    manifest = consoles.site_manifest()
    assert manifest["schema_version"] == 1
    ids = [c["id"] for c in manifest["consoles"]]
    assert ids == [c.id for c in consoles.CONSOLES]
    # No local kit compilers may leak into the checked-in manifest.
    for c in manifest["consoles"]:
        for comp in c["compilers"]:
            assert "own-" not in comp["id"]

    manifest_file = Path(__file__).resolve().parent.parent / "site" / "consoles.json"
    assert manifest_file.is_file(), "site/consoles.json must be kept up to date via `python -m decompnet.consoles --write`"
    assert json.loads(manifest_file.read_text(encoding="utf-8")) == manifest


def test_api_state_and_refresh_route_apply_site_config(tmp_path, monkeypatch):
    payload = _sample_payload()
    monkeypatch.setattr(site_config, "_fetch_bytes", lambda url: json.dumps(payload).encode("utf-8"))

    home = tmp_path / "home"
    home.mkdir()
    net = engine.RomNetwork(home / "app.db", home)
    secret = "test-secret"
    mcp, manager, security, _quit = server.build(net, home, 6474, secret)
    app = mcp.streamable_http_app(transport_security=security, host="127.0.0.1")
    headers = {"User-Agent": f"{window.TOKEN_AGENT}{secret}", "X-Decomp": "1"}

    try:
        with TestClient(app, base_url="http://127.0.0.1:6474", headers=headers) as client:
            r = client.post("/api/site-config/refresh")
            assert r.status_code == 200
            body = r.json()
            assert body["ok"] is True
            assert body["platforms"] == 3
            assert body["announcement"]["id"] == 7

            st = client.get("/api/state").json()
            assert st["site_announcement"]["message"] == "New release 1.0.12 is out."
            ps2 = next(c for c in st["consoles"] if c["id"] == "ps2")
            assert ps2["status"] == "supported"
            assert ps2["status_label"] == "Supported"
            assert ps2["status_note"] == "EE-GCC and CodeWarrior compilers verified."
    finally:
        manager.shutdown()
