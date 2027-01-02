"""A second launch while the first is starting, and a launch that fails (issue #507)."""
import argparse
import io
import json
import sqlite3
import sys
import threading

import pytest

from decompnet import compiler, store
from decompnet.app import cli, support, window


@pytest.fixture(autouse=True)
def not_serving(monkeypatch):
    monkeypatch.setattr(support, "SERVING", False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("DECOMP_HOME", str(tmp_path))
    monkeypatch.setenv("DECOMP_WINDOW", "0")
    monkeypatch.setattr(window, "tell_desktop", lambda title, text: None)  # no real box
    (tmp_path / ".decomp").mkdir()
    return tmp_path / ".decomp"


def test_a_second_launch_says_the_first_is_still_starting(home, monkeypatch, capsys):
    monkeypatch.setattr(cli, "STARTING_WAIT_SECONDS", 0.2)
    first = compiler._lock(home / "app.lock", create=True)
    assert first is not None and compiler._lock(home / "app.lock", create=True) is None
    assert cli.run(argparse.Namespace(port=6464)) == 1
    assert "still starting" in capsys.readouterr().err
    assert not (home / "server.json").exists()
    first.close()
    again = compiler._lock(home / "app.lock", create=True)
    assert again is not None
    again.close()


def test_a_second_launch_finds_the_first_once_it_is_up(home, monkeypatch, capsys):
    first = compiler._lock(home / "app.lock", create=True)
    answers = iter([None, None, {"port": 1, "secret": "s"}])
    monkeypatch.setattr(cli, "replace_older", lambda path: next(answers))
    monkeypatch.setattr(cli, "_call", lambda *a: {"window": True})
    assert cli.run(argparse.Namespace(port=6464)) == 0
    assert "already running" in capsys.readouterr().out
    first.close()


def test_a_failed_launch_lets_go_of_the_lock(home, monkeypatch):
    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("decompnet.app.engine.RomNetwork", locked)
    with pytest.raises(sqlite3.OperationalError):
        cli.run(argparse.Namespace(port=6464))
    again = compiler._lock(home / "app.lock", create=True)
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


def _lock_is_free(home):
    f = compiler._lock(home / "app.lock", create=True)
    if f:
        f.close()
    return f is not None


def _broken_database(monkeypatch):
    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("decompnet.app.engine.RomNetwork", locked)


def test_the_lock_is_free_while_the_error_is_still_being_handled(home, monkeypatch):
    _broken_database(monkeypatch)
    try:
        cli.run(argparse.Namespace(port=6464))
    except sqlite3.OperationalError:  # the traceback keeps run()'s frame, as it does under the excepthook
        assert _lock_is_free(home)


@pytest.mark.parametrize("failing", ["window", "port"])
def test_the_lock_is_free_while_a_box_is_shown(home, monkeypatch, failing):
    free = []
    monkeypatch.setattr(window, "tell_desktop", lambda title, text: free.append(_lock_is_free(home)))
    monkeypatch.setattr(support, "unseen", lambda: True)
    if failing == "window":
        monkeypatch.setattr(window, "wanted", lambda: True)
        monkeypatch.setattr(window, "missing", lambda: "no window here")
        assert cli.run(argparse.Namespace(port=6464)) == 1
    else:
        def taken(*a, **k):
            raise SystemExit("no free port")

        monkeypatch.setattr(cli, "_listen", taken)
        with pytest.raises(SystemExit):
            cli.run(argparse.Namespace(port=6464))
    assert free == [True]


def test_a_failed_serve_with_no_terminal_asks_for_no_box(home, monkeypatch):
    said = []
    monkeypatch.setattr(window, "tell_desktop", lambda title, text: said.append(text))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    monkeypatch.setattr(support, "unseen", lambda: True)
    _broken_database(monkeypatch)
    with pytest.raises(sqlite3.OperationalError) as failed:
        cli.run(argparse.Namespace(port=6464), serve=True)
    sys.excepthook(failed.type, failed.value, failed.tb)
    assert said == []


def test_a_menu_launch_on_linux_has_nobody_reading_stderr(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    assert support.unseen()


def test_a_lock_that_cannot_be_opened_says_why(home):
    (home / "app.lock").mkdir()
    with pytest.raises(OSError):
        cli.run(argparse.Namespace(port=6464))
