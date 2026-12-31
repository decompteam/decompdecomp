"""A second launch while the first is starting, and a launch that fails (issue #507)."""
import argparse
import json
import sqlite3
import sys
import threading

import pytest

from decompnet import store
from decompnet.app import cli, support, window


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("DECOMP_HOME", str(tmp_path))
    monkeypatch.setenv("DECOMP_WINDOW", "0")
    (tmp_path / ".decomp").mkdir()
    return tmp_path / ".decomp"


def test_a_second_launch_says_the_first_is_still_starting(home, monkeypatch, capsys):
    monkeypatch.setattr(cli, "STARTING_WAIT_SECONDS", 0.2)
    first = cli._lock_home(home / "app.lock")
    assert first is not None and cli._lock_home(home / "app.lock") is None
    assert cli.run(argparse.Namespace(port=6464)) == 1
    assert "still starting" in capsys.readouterr().err
    assert not (home / "server.json").exists()
    first.close()
    again = cli._lock_home(home / "app.lock")
    assert again is not None
    again.close()


def test_a_launch_that_fails_keeps_server_json_and_says_why(home, monkeypatch):
    before = json.dumps({"port": 1, "secret": "s", "pid": 1})
    (home / "server.json").write_text(before)
    monkeypatch.setattr(cli, "_running_version", lambda port: None)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("decompnet.app.engine.RomNetwork", locked)
    with pytest.raises(sqlite3.OperationalError):
        cli.run(argparse.Namespace(port=6464))
    assert (home / "server.json").read_text() == before


def test_an_uncaught_error_with_no_terminal_is_shown(tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(window, "tell_desktop", lambda title, text: said.append(text))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    support.file_log(tmp_path / "decomp.log")
    monkeypatch.setattr(sys, "stderr", None)  # pythonw
    sys.excepthook(ValueError, ValueError("database is locked"), None)
    assert "database is locked" in said[0] and "decomp.log" in said[0]


def test_the_database_waits_for_another_process(tmp_path, monkeypatch):
    seen = {}
    real = sqlite3.connect
    monkeypatch.setattr(store.sqlite3, "connect", lambda *a, **k: seen.update(k) or real(*a, **k))
    store.Store(tmp_path / "decomp.db").conn.close()
    assert seen["timeout"] == store.BUSY_WAIT_SECONDS > 5
