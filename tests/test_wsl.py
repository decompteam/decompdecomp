"""WSL compiler staging: complete tool caches, fresh installs, quoted paths, and real 32-bit compiles when installed."""

import errno
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from decompnet import toolchains, wsl
from decompnet.compiler import CompilerConfig, compile_source
from decompnet.elfobj import extract_function
from decompnet.project import compiler_config


@pytest.fixture
def tool_cache(tmp_path, monkeypatch):
    directories = tuple(tmp_path / name for name in ("compiler's tools", "runtime-i386"))
    for directory in directories:
        directory.mkdir()
        (directory / toolchains.MANIFEST).write_text('{"version":1}')
    monkeypatch.setattr(wsl, "_prepared_tools", set())
    monkeypatch.setattr(wsl, "_cache_directory", lambda: "/home/test/.cache/decompnet/toolchains")
    monkeypatch.setattr(wsl, "path", str)
    calls = []

    def run(argv, cwd, timeout):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(wsl, "run", run)
    return directories, calls


def test_parallel_compiles_share_one_complete_linux_tool_cache(tool_cache):
    from concurrent.futures import ThreadPoolExecutor

    directories, calls = tool_cache
    with ThreadPoolExecutor(4) as pool:
        paths = list(pool.map(lambda _: wsl.prepare_tools(directories), range(8)))
    assert len(calls) == 1 and all(path == paths[0] for path in paths)
    assert all(path.startswith("/home/test/.cache/decompnet/toolchains/") for path in paths[0])
    script = calls[0][-1]
    assert f"cp -R {shlex.quote(str(directories[0]))}" in script
    assert 'mv -T "$stage"' in script and '/.ready' in script


def test_reinstalling_a_compiler_gets_a_fresh_linux_copy(tool_cache):
    directories, calls = tool_cache
    first = wsl.prepare_tools(directories)
    (directories[0] / toolchains.MANIFEST).write_text('{"version":2}')
    assert wsl.prepare_tools(directories) != first and len(calls) == 2


def test_your_own_compilers_folder_needs_no_manifest_and_a_changed_file_gets_a_fresh_copy(tool_cache):
    """A kit's folder is the user's own: it has no install manifest, and every compile failed on Windows."""
    directories, calls = tool_cache
    (directories[0] / toolchains.MANIFEST).unlink()
    (directories[0] / "bin").mkdir()
    (directories[0] / "bin" / "cc1").write_bytes(b"one")
    first = wsl.prepare_tools(directories)
    assert wsl.prepare_tools(directories) == first and len(calls) == 1
    (directories[0] / "bin" / "cc1").write_bytes(b"another")
    assert wsl.prepare_tools(directories) != first and len(calls) == 2


def test_a_failed_linux_copy_is_not_cached(tool_cache, monkeypatch):
    directories, _ = tool_cache
    calls = []

    def failed(argv, *args):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "no space left")
    monkeypatch.setattr(wsl, "run", failed)
    for _ in range(2):
        with pytest.raises(OSError, match="no space left"):
            wsl.prepare_tools(directories)
    assert len(calls) == 2 and not wsl._prepared_tools


def test_linux_keeps_using_the_original_pinned_compiler(monkeypatch, tmp_path):
    monkeypatch.setattr(toolchains.sys, "platform", "linux")
    monkeypatch.delenv("DECOMP_WSL", raising=False)
    monkeypatch.setattr(toolchains, "runtime_dirs", lambda _: (tmp_path,))
    monkeypatch.setattr(wsl, "prepare_tools", lambda *_: pytest.fail("a native Linux compiler was copied to WSL"))
    cfg = compiler_config(tmp_path, {"compiler": {"toolchain": "gcc-2.7.2-kmc"}})
    assert not cfg.wsl and cfg.cmd[0].startswith(str(tmp_path))


def test_windows_compiles_headers_from_paths_with_spaces_and_unicode(tmp_path):
    if sys.platform != "win32" or toolchains.installed("gcc-2.7.2-kmc") is None:
        pytest.skip("needs the pinned N64 compiler on Windows and WSL 2")
    if not wsl.status()[0]:
        pytest.skip("needs a working WSL 2 distribution")
    headers = tmp_path / "headers with spaces ü"
    headers.mkdir()
    (headers / "extra.h").write_bytes(b'#define ANSWER \\\r\n7\r\n')
    cfg = compiler_config(tmp_path, {"compiler": {"toolchain": "gcc-2.7.2-kmc"}})
    cfg.include_dirs = (str(headers),)
    result = compile_source(cfg, '#include "extra.h"\n', 'int example(void) { return ANSWER; }')
    plain = compile_source(cfg, '', 'int example(void) { return 7; }')
    assert result.ok and plain.ok, result.log + plain.log
    assert extract_function(result.obj, "example").code == extract_function(plain.obj, "example").code


def test_wsls_memory_has_a_windows_path_and_back(monkeypatch):
    monkeypatch.setattr(wsl.sys, "platform", "win32")
    monkeypatch.setattr(wsl, "_run", lambda args, timeout: (0, "Debian\nwsl: A localhost proxy configuration was detected"))
    monkeypatch.setattr(wsl.os.path, "isdir", lambda p: p == "\\\\wsl.localhost\\Debian\\dev\\shm")
    wsl.shm.cache_clear()
    try:
        assert wsl.shm() == "\\\\wsl.localhost\\Debian\\dev\\shm"
        assert wsl.path(wsl.shm() + "\\decompnet-1\\func.c") == "/dev/shm/decompnet-1/func.c"
    finally:
        wsl.shm.cache_clear()


def test_wsls_memory_uses_wsl_dollar_on_windows_10_and_none_when_unc_is_missing(monkeypatch):
    """Older Windows 10 WSL builds only expose \\\\wsl$\\<distro>, and a broken Plan 9 provider exposes neither."""
    monkeypatch.setattr(wsl.sys, "platform", "win32")
    monkeypatch.setattr(wsl, "_run", lambda args, timeout: (0, "Ubuntu-20.04\n"))
    monkeypatch.setattr(wsl.os.path, "isdir", lambda p: p == "\\\\wsl$\\Ubuntu-20.04\\dev\\shm")
    wsl.shm.cache_clear()
    try:
        assert wsl.shm() == "\\\\wsl$\\Ubuntu-20.04\\dev\\shm"
        assert wsl.path(wsl.shm() + "\\decompnet-1\\func.c") == "/dev/shm/decompnet-1/func.c"
        wsl.shm.cache_clear()
        monkeypatch.setattr(wsl.os.path, "isdir", lambda p: False)
        assert wsl.shm() is None
    finally:
        wsl.shm.cache_clear()


def test_wsl_compile_wakes_stopped_wsl_and_retries_in_memory(tmp_path, monkeypatch, caplog):
    """WSL stops itself while idle and drops its Plan 9 share: an OSError wakes WSL once and retries in /dev/shm."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from decompnet import compiler

    shm_dir = tmp_path / "wsl-shm"
    shm_dir.mkdir()
    awake = {"yes": False}
    wakes = []
    failed_together = threading.Barrier(4)

    def fake_probe():
        wakes.append(1)
        awake["yes"] = True
        return str(shm_dir)

    real_mkdtemp = compiler.tempfile.mkdtemp

    def guarded_mkdtemp(suffix=None, prefix=None, dir=None, *args, **kwargs):
        if dir is not None and str(dir) == str(shm_dir) and not awake["yes"]:
            failed_together.wait(timeout=5)
            raise FileNotFoundError(2, "The network path was not found", f"{dir}\\decompnet-stopped")
        return real_mkdtemp(suffix, prefix, dir, *args, **kwargs)

    ran = []

    def fake_run(args, **kwargs):
        script = Path(args[-1])
        ran.append((script.parent, script.read_text()))
        (script.parent / "func.o").write_bytes(b"ok")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(wsl, "_probe_shm", fake_probe)
    monkeypatch.setattr(wsl, "path", str)
    monkeypatch.setattr(wsl.subprocess, "run", fake_run)
    monkeypatch.setattr(compiler.tempfile, "mkdtemp", guarded_mkdtemp)
    compiler.configure_compile_dir("")
    wsl.shm.cache_clear()
    try:
        assert wsl.shm() == str(shm_dir)  # initial probe while WSL is up
        assert len(wakes) == 1
        awake["yes"] = False  # WSL went idle and stopped between compiles

        with caplog.at_level("WARNING", logger="decompdecomp"):
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(
                    lambda _: compile_source(CompilerConfig(cmd=["cc", "{src}"], wsl=True), "", "int f(void) { return 1; }"),
                    range(4),
                ))
        assert all(r.ok and r.obj == b"ok" for r in results)
        assert len(wakes) == 2  # all four concurrent workers shared one wake
        assert all(work.parent == shm_dir for work, _ in ran)
        assert all(body.startswith(f"cd {shlex.quote(str(work))}") for work, body in ran)  # direct in /dev/shm, no copy
        assert not [r for r in caplog.records if "WSL /dev/shm" in r.getMessage()]
    finally:
        wsl.shm.cache_clear()
        compiler.configure_compile_dir("")


def test_wsl_compile_falls_back_to_staged_dev_shm_when_unc_is_unreachable(tmp_path, monkeypatch, caplog):
    """When neither \\\\wsl.localhost\\ nor \\\\wsl$\\ can be opened, compiles stage into WSL's /dev/shm instead."""
    from decompnet import compiler

    scripts = []

    def fake_run(args, **kwargs):
        body = Path(args[-1]).read_text()
        scripts.append(body)
        # Extract the Windows work folder copied back to by the staged script (`cp func.o <here>/func.o`)
        dest = None
        for line in body.splitlines():
            if line.startswith("[ ! -e func.o ] || cp func.o "):
                dest = shlex.split(line.split("|| ", 1)[1])[2]
        assert dest is not None
        if "func.c" in body and "func.cpp" not in body and "cc-cpp" in body:
            return subprocess.CompletedProcess(args, 1, b"", b"not C")
        Path(dest).write_bytes(b"staged-cpp" if "func.cpp" in body else b"staged-ok")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(wsl, "_probe_shm", lambda: None)
    monkeypatch.setattr(wsl, "path", str)
    monkeypatch.setattr(wsl.subprocess, "run", fake_run)
    monkeypatch.setattr(wsl, "_cancellable_script", lambda script, *_: fake_run([script]))
    monkeypatch.setattr(compiler, "_OWN", str(tmp_path))
    compiler.configure_compile_dir("")
    wsl.shm.cache_clear()
    try:
        with caplog.at_level("WARNING", logger="decompdecomp"):
            first = compile_source(CompilerConfig(cmd=["cc", "{src}", "-I{include}", "-o", "{obj}"], wsl=True),
                                   "int h;\n", "int f(void) { return 1; }")
            second = compile_source(CompilerConfig(cmd=["cc-cpp", "{src}", "-I{include}", "-o", "{obj}"], wsl=True,
                                                   cplusplus=True),
                                    "int h;\n", "struct A { int x; }; int A::f() { return x; }")
        assert first.ok and first.obj == b"staged-ok" and first.language == "c", first.log
        assert second.ok and second.obj == b"staged-cpp" and second.language == "c++", second.log
        assert len(scripts) == 3  # C compile, then C try + C++ retry
        for body in scripts:
            assert "/dev/shm/decompnet-" in body and "/tmp/decompnet-" not in body
            assert "TMPDIR=/dev/shm/decompnet-" in body  # compiler temps stay in WSL RAM, never /mnt/...
            assert "cp func.o " in body
        warnings = [r.getMessage() for r in caplog.records if "WSL /dev/shm" in r.getMessage()]
        assert len(warnings) == 1  # logged once, never spammed per permuter iteration
    finally:
        wsl.shm.cache_clear()
        compiler.configure_compile_dir("")


def test_wsl_compile_falls_back_when_share_still_fails_after_wake(tmp_path, monkeypatch, caplog):
    """If mkdir on the UNC share still raises WinError 53 even after waking WSL, fall back, cache None, and warn once."""
    from decompnet import compiler

    bad = tmp_path / "gone-share"  # never created, so mkdtemp always raises FileNotFoundError
    wakes = []

    def fake_probe():
        wakes.append(1)
        return str(bad)

    def fake_run(args, **kwargs):
        body = Path(args[-1]).read_text()
        for line in body.splitlines():
            if line.startswith("[ ! -e func.o ] || cp func.o "):
                Path(shlex.split(line.split("|| ", 1)[1])[2]).write_bytes(b"ok")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(wsl, "_probe_shm", fake_probe)
    monkeypatch.setattr(wsl, "path", str)
    monkeypatch.setattr(wsl.subprocess, "run", fake_run)
    monkeypatch.setattr(wsl, "_cancellable_script", lambda script, *_: fake_run([script]))
    monkeypatch.setattr(compiler, "_OWN", str(tmp_path))
    compiler.configure_compile_dir("")
    wsl.shm.cache_clear()
    try:
        with caplog.at_level("WARNING", logger="decompdecomp"):
            for _ in range(3):
                res = compile_source(CompilerConfig(cmd=["cc", "{src}", "-o", "{obj}"], wsl=True), "",
                                     "int f(void) { return 1; }")
                assert res.ok and res.obj == b"ok", res.log
        assert len(wakes) == 2  # initial probe + one wake; later compiles go straight to staged mode
        warnings = [r.getMessage() for r in caplog.records if "WSL /dev/shm" in r.getMessage()]
        assert len(warnings) == 1
    finally:
        wsl.shm.cache_clear()
        compiler.configure_compile_dir("")


def test_everything_a_wsl_compile_writes_is_in_its_work_folder_in_memory(tmp_path, monkeypatch):
    """Its script was in Windows' TEMP, GCC's temporary files in WSL's /tmp: both on the SSD, for every compile."""
    ran = []

    def run(args, **kwargs):
        script = Path(args[-1])
        ran.append((script, script.read_text()))
        (script.parent / "func.o").write_bytes(b"ok")
        return subprocess.CompletedProcess(args, 0, b"", b"")
    monkeypatch.setattr(wsl, "shm", lambda: str(tmp_path))
    monkeypatch.setattr(wsl, "path", str)
    monkeypatch.setattr(wsl.subprocess, "run", run)
    assert compile_source(CompilerConfig(cmd=["cc", "{src}"], wsl=True), "", "int f(void) { return 1; }").obj == b"ok"
    (script, body), = ran
    work = script.parent
    assert work.parent == tmp_path and not work.exists()
    command = shlex.join(["env", f"TMPDIR={work}", "cc", f"{work}/func.c"])  # (a Windows path is quoted)
    assert body == f"cd {shlex.quote(str(work))} || exit {wsl.SETUP_FAILED}\nexec {command}\n"


def test_a_builds_script_stays_out_of_the_users_project(tmp_path, monkeypatch):
    scripts = []
    monkeypatch.setattr(wsl, "path", str)
    monkeypatch.setattr(wsl, "_cancellable_script", lambda script, *_: scripts.append((Path(script).parent, Path(script).read_text()))
                        or subprocess.CompletedProcess([script], 0, b"", b""))
    wsl.run(["true"], tmp_path, 10, outputs=["func.o"])
    assert scripts[0][0] != tmp_path and "/dev/shm/decompnet-" in scripts[0][1] and "/tmp/decompnet-" not in scripts[0][1]


@pytest.fixture
def local_wsl(tmp_path, monkeypatch):
    """A stand-in wsl.exe that runs the scripts here, with real processes; the "share" is a folder of its own."""
    if sys.platform == "win32":
        pytest.skip("the stand-in runs the scripts in this system's own sh")
    programs = tmp_path / "bin"
    programs.mkdir()
    (programs / "wsl").write_text('#!/bin/sh\nshift\nexec "$@"\n')
    if shutil.which("setsid") is None:  # (macOS has none)
        (programs / "setsid").write_text(f"#!{sys.executable}\nimport os, sys\nos.setsid()\nos.execvp(sys.argv[1], sys.argv[1:])\n")
    for program in programs.iterdir():
        program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("DECOMP_WSL", str(programs / "wsl"))
    share = tmp_path / "shm"
    share.mkdir()
    monkeypatch.setattr(wsl, "_probe_shm", lambda: str(share))
    wsl.shm.cache_clear()
    yield share
    wsl.shm.cache_clear()


@pytest.mark.parametrize("check", [None, lambda: None])
def test_a_staged_run_stopped_at_its_time_limit_leaves_nothing_in_wsls_memory(local_wsl, tmp_path, check):
    work, stage, pids = tmp_path / "work", local_wsl / "stage", tmp_path / "pids"
    work.mkdir()
    (work / "func.c").write_text("int x;\n")
    program = f"sleep 60 & echo $$ $! > {shlex.quote(str(pids))}; wait"
    with pytest.raises(subprocess.TimeoutExpired):
        wsl.run(["sh", "-c", program], work, 2, outputs=["func.o"], stage=str(stage), check_cancel=check)
    assert not stage.exists()
    running = pids.read_text().split()
    assert len(running) == 2  # the compiler and the program it started, both stopped
    deadline = time.monotonic() + 5
    while (left := subprocess.run(["ps", "-o", "stat=", "-p", ",".join(running)], capture_output=True, text=True).stdout
           .replace("Z", "").strip()) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not left


def test_wsls_missing_memory_is_looked_at_again_later(monkeypatch):
    """One slow start of WSL kept every compile on the disk until the app was restarted."""
    answers = [None, "share", "share"]
    monkeypatch.setattr(wsl, "_probe_shm", lambda: answers.pop(0))
    wsl.shm.cache_clear()
    try:
        assert wsl.shm() is None and wsl.shm() is None  # not at every compile: they all wait for the look
        monkeypatch.setattr(wsl, "_LOOK_AGAIN", 0)
        assert wsl.shm() == "share" and wsl.shm() == "share" and len(answers) == 1
        monkeypatch.setattr(wsl, "_LOOK_AGAIN", 300)
        wsl.disable_shm(wsl._shm_gen)
        assert wsl.shm() is None
        monkeypatch.setattr(wsl, "_LOOK_AGAIN", 0)
        assert wsl.shm() == "share"
    finally:
        wsl.shm.cache_clear()


def test_wsls_full_memory_is_an_error_and_not_a_missing_share(local_wsl, monkeypatch):
    from decompnet import compiler

    def full(files, target):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(compiler, "_write_headers", full)
    with pytest.raises(OSError, match="No space left"):
        compile_source(CompilerConfig(cmd=["true"], wsl=True), "", "int x;")
    assert wsl.shm() == str(local_wsl) and not list(local_wsl.iterdir())


def test_wsls_own_failure_is_not_blamed_on_the_c(local_wsl, monkeypatch, tmp_path):
    from decompnet import compiler

    monkeypatch.setattr(wsl, "_probe_shm", lambda: None)  # staged
    monkeypatch.setattr(compiler, "_OWN", str(tmp_path))
    monkeypatch.setattr(wsl, "stage_dir", lambda: str(local_wsl / "stage"))
    refused = compile_source(CompilerConfig(cmd=["sh", "-c", "echo bad C; exit 1"], wsl=True), "", "int x;")
    assert not refused.ok and refused.log == "bad C\n"
    assert compile_source(CompilerConfig(cmd=["sh", "-c", "echo ok > func.o"], wsl=True), "", "int x;").obj == b"ok\n"
    assert not list(local_wsl.iterdir())
    (local_wsl / "file").touch()
    monkeypatch.setattr(wsl, "stage_dir", lambda: str(local_wsl / "file/stage"))
    with pytest.raises(OSError, match="WSL couldn't set up the compile"):
        compile_source(CompilerConfig(cmd=["true"], wsl=True), "", "int x;")


@pytest.mark.parametrize("stops", [1, 9])
def test_a_compile_wsl_stopped_under_is_done_once_more(local_wsl, monkeypatch, stops):
    """`wsl --shutdown` empties /dev/shm, the work folder of a compile that was about to run with it."""
    from decompnet import compiler

    run, runs = compiler._exec, []

    def stopping(cfg, work, *args, **kwargs):
        runs.append(work)
        if len(runs) <= stops:
            shutil.rmtree(work)
        return run(cfg, work, *args, **kwargs)
    monkeypatch.setattr(compiler, "_exec", stopping)
    cfg = CompilerConfig(cmd=["sh", "-c", "echo ok > func.o"], wsl=True)
    if stops == 1:
        assert compile_source(cfg, "", "int x;").obj == b"ok\n"
    else:
        with pytest.raises(OSError):
            compile_source(cfg, "", "int x;")
    assert len(runs) == 2 and not list(local_wsl.iterdir())
