"""Running the Linux-only period compilers on Windows, through WSL 2.

KMC GCC (N64) and EE-GCC (PS2) exist only as Linux programs. On Windows they're
installed like any toolchain (downloaded and checked on the Windows side, under the user's toolchain folder) and run
inside WSL 2, from cached copies on its Linux filesystem. WSL 1 can't run them: their compilers are 32-bit.

Commands go to WSL as a small shell script in the compile's own folder, so nothing in them depends on how wsl.exe
splits a Windows command line.
"""

from __future__ import annotations

import functools
import hashlib
import os
import posixpath
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PureWindowsPath

INSTALL = "In PowerShell as administrator: wsl --install (then restart Windows and open Ubuntu once to finish)"
_lock = threading.Lock()
_status: tuple[bool, str, float] | None = None
_mount: str | None = None
_tools_lock = threading.Lock()
_prepared_tools: set[str] = set()
_shm_lock = threading.RLock()
_shm_probed = False
_shm_path: str | None = None
_shm_gen = 0
_shm_looked = 0.0  # when the share was last found missing
_LOOK_AGAIN = 300  # seconds; a look can take a while (a dead share answers late) and every WSL compile waits for it
SETUP_FAILED = 125  # run()'s script couldn't copy or enter a folder: WSL's trouble, not the command's (as env's own 125)


@functools.cache
def _cache_directory() -> str:
    code, home = _run(["-e", "printenv", "HOME"], 30)
    home = home.strip()
    if code or not home.startswith("/") or "\n" in home:
        # Some WSL distributions don't export HOME to commands started with `wsl -e`. The default user's passwd
        # entry still gives us a persistent place for the compiler cache.
        code, entry = _run(["-e", "sh", "-c", 'getent passwd "$(id -u)"'], 30)
        fields = entry.strip().split(":") if not code else []
        home = fields[5] if len(fields) > 5 else ""
    if not home.startswith("/") or "\n" in home:
        raise OSError("WSL couldn't find its home directory for the compiler cache")
    # WSL may stop between compiles. /tmp can be cleared at its next start while this Windows process lives on.
    return home.rstrip("/") + "/.cache/decompnet/toolchains"


def wanted() -> bool:
    """Whether Linux-only toolchains go through WSL here (Windows; DECOMP_WSL points tests at a stand-in)."""
    return sys.platform == "win32" or bool(os.environ.get("DECOMP_WSL"))


def exe() -> str | None:
    """Where wsl.exe is (DECOMP_WSL can name a stand-in), or None."""
    if os.environ.get("DECOMP_WSL"):
        return os.environ["DECOMP_WSL"]
    found = shutil.which("wsl")
    if found:
        return found
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "wsl.exe"
    return str(system) if system.exists() else None


def _text(raw: bytes) -> str:
    """wsl.exe's own messages are UTF-16; what the Linux side prints is UTF-8."""
    if b"\x00" in raw[:200]:
        return raw.decode("utf-16-le", errors="replace").replace("\x00", "")
    return raw.decode("utf-8", errors="replace")


def _run(args: list[str], timeout: float) -> tuple[int, str]:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    res = subprocess.run([exe() or "wsl", *args], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                         creationflags=flags)
    return res.returncode, (_text(res.stdout) + _text(res.stderr)).strip()


def status() -> tuple[bool, str]:
    """(usable, why not): WSL 2 with a Linux distribution that starts. A yes is kept; a no is checked again after a
    minute (the user may be installing WSL right now)."""
    global _status
    with _lock:
        if _status is not None and (_status[0] or time.time() - _status[2] < 60):
            return _status[0], _status[1]
        ok, why = _check()
        _status = (ok, why, time.time())
        return ok, why


def _check() -> tuple[bool, str]:
    if not exe():
        return False, f"WSL isn't installed. {INSTALL}."
    try:
        code, out = _run(["-e", "uname", "-r"], timeout=120)  # the first call starts the WSL machine
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"WSL didn't start ({e}). {INSTALL}."
    if code != 0:
        return False, f"WSL has no working Linux distribution yet ({out[-200:] or code}). {INSTALL}."
    if "microsoft" in out.lower() and "wsl2" not in out.lower() and "standard" not in out.lower():
        return False, ("WSL 1 can't run these 32-bit compilers: switch to WSL 2 (PowerShell: "
                       "wsl --set-default-version 2, then wsl --set-version <distribution> 2).")
    return True, ""


def path(p: str | Path) -> str:
    """A Windows path as WSL sees it (C:\\Users\\me -> /mnt/c/Users/me). Unchanged off Windows."""
    if sys.platform != "win32":
        return str(p)
    unc = PureWindowsPath(str(p))
    if unc.drive.lower().startswith(("\\\\wsl.localhost\\", "\\\\wsl$\\")):  # WSL's own files as Windows reaches them (shm)
        return "/" + "/".join(unc.parts[1:])
    win = PureWindowsPath(os.path.abspath(str(p)))
    drive = win.drive.rstrip(":").lower()
    if not drive or len(drive) != 1:
        raise ValueError(f"{p} isn't on a drive letter WSL can reach")
    rest = "/".join(win.parts[1:])
    return f"{mount()}{drive}/{rest}".rstrip("/")


def mount() -> str:
    """Where WSL mounts Windows drives: /mnt/ unless the distribution's wsl.conf says otherwise."""
    global _mount
    if _mount is None:
        _mount = "/mnt/"
        try:
            code, out = _run(["-e", "wslpath", "-u", "C:\\"], timeout=60)
            if code == 0 and out.strip().endswith("/c/"):
                _mount = out.strip()[:-2]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return _mount


def stage_dir() -> str:
    """A new folder in WSL's /dev/shm (memory), for run(stage=...)."""
    return f"/dev/shm/decompnet-{secrets.token_hex(8)}"


def _probe_shm() -> str | None:
    if sys.platform != "win32":
        return "/dev/shm"
    try:
        code, out = _run(["-e", "printenv", "WSL_DISTRO_NAME"], 60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if code or not out:
        return None
    distro = out.splitlines()[0].strip()  # (wsl.exe's own warnings come after)
    if not distro:
        return None
    # Windows 11 and Store WSL expose \\wsl.localhost\<distro>; older Windows 10 inbox WSL only exposes \\wsl$\<distro>.
    # Checking os.path.isdir picks whichever share works here and spots a broken Plan 9 provider once up front.
    for prefix in ("wsl.localhost", "wsl$"):
        candidate = f"\\\\{prefix}\\{distro}\\dev\\shm"
        if os.path.isdir(candidate):
            return candidate
    return None


def shm() -> str | None:
    """WSL's /dev/shm, which is memory, as Windows reaches it: where a compile works. Its work folder was in Windows'
    TEMP, and a copy of it in WSL's /tmp, on WSL's virtual disk: both on the SSD, for every compile.

    Returns None when neither \\\\wsl.localhost\\ nor \\\\wsl$\\ is reachable from Windows so compile_source can stage
    into WSL's /dev/shm through wsl.run instead. A None is looked at again after a few minutes: WSL may only have been
    slow to start (#504)."""
    global _shm_probed, _shm_path, _shm_gen, _shm_looked
    with _shm_lock:
        if not _shm_probed or (_shm_path is None and time.monotonic() - _shm_looked >= _LOOK_AGAIN):
            _shm_path = _probe_shm()
            _shm_probed = True
            _shm_gen += 1
            _shm_looked = time.monotonic()
        return _shm_path


def refresh_shm(seen_gen: int) -> str | None:
    """Wake WSL and re-check its /dev/shm UNC share after an OSError on `seen_gen` (for instance, WSL auto-stopped
    while idle and tore down its Plan 9 share). Concurrent compiles that failed on the same probe share one wake."""
    global _shm_probed
    with _shm_lock:
        if _shm_probed and _shm_gen != seen_gen:
            return _shm_path
        _shm_probed = False
        return shm()


def disable_shm(seen_gen: int) -> None:
    """Leave the Windows UNC path alone for a while after a fresh wake still couldn't create a work folder there."""
    global _shm_path, _shm_gen, _shm_looked
    with _shm_lock:
        if _shm_probed and _shm_gen == seen_gen:
            _shm_path = None
            _shm_gen += 1
            _shm_looked = time.monotonic()


def _clear_shm_cache() -> None:
    global _shm_probed, _shm_path
    with _shm_lock:
        _shm_probed = False
        _shm_path = None


shm.cache_clear = _clear_shm_cache  # type: ignore[attr-defined]


def prepare_tools(directories: tuple[Path, ...]) -> tuple[str, ...]:
    """Keep a Linux-side copy of the pinned compiler and its dependencies, keyed by their install manifests
    (the user's own compiler has none: by its files' sizes and times).

    EE-GCC's 32-bit access() cannot find its compiler passes on a Windows drive, even when the source is staged
    in Linux. Copying the toolchain too fixes that. The complete tree is published by rename, so parallel starts
    never see half a compiler; a fresh install gets a fresh cache without modifying another app's copy.
    """
    digest = hashlib.sha256(b"tool-cache-v1")
    for directory in directories:
        digest.update(str(directory.resolve()).encode("utf-8"))
        manifest = directory / ".decompnet-toolchain.json"
        if manifest.is_file():
            digest.update(manifest.read_bytes())
        else:  # a compiler of the user's own, where they keep it: a changed file gets a fresh copy
            for file in sorted(directory.rglob("*")):
                if file.is_file():
                    info = file.stat()
                    digest.update(f"{file.relative_to(directory)}\0{info.st_size}\0{info.st_mtime_ns}\0".encode("utf-8"))
    cache = f"{_cache_directory()}/{digest.hexdigest()[:24]}"
    result = tuple(f"{cache}/{directory.name}" for directory in directories)
    q = shlex.quote
    with _tools_lock:
        if cache in _prepared_tools:
            return result
        lines = [f"mkdir -p {q(_cache_directory())} || exit 1", f"if [ ! -f {q(cache + '/.ready')} ]; then",
                 f"  stage=$(mktemp -d {q(cache + '.XXXXXX')}) || exit 1",
                 "  trap 'rm -rf \"$stage\"' EXIT"]
        lines += [f'  cp -R {q(path(directory))} "$stage"/{q(directory.name)} || exit 1' for directory in directories]
        lines += ['  touch "$stage/.ready" || exit 1',
                  f'  mv -T "$stage" {q(cache)} 2>/dev/null || [ -f {q(cache + "/.ready")} ] || exit 1', "fi"]
        with tempfile.TemporaryDirectory(prefix="decomp-wsl-tools-") as work:
            copied = run(["sh", "-c", "\n".join(lines)], Path(work), 120)
        if copied.returncode:
            raise OSError(f"WSL couldn't copy the compiler to its Linux filesystem: {copied.stderr[-400:]}")
        _prepared_tools.add(cache)
    return result


def run(argv: list[str], cwd: Path, timeout: float, *, outputs: list[str] | None = None,
        inputs: list[str] | None = None, stage: str | None = None, check_cancel=None) -> subprocess.CompletedProcess:
    """Run `argv` (WSL paths) inside WSL in `cwd` (a Windows folder). The command travels as a small script in `cwd`
    (with `outputs`, in the temp folder: `cwd` is the user's), so nothing depends on how wsl.exe splits a Windows
    command line.

    With `outputs`, it runs in `stage` (a new folder in WSL's /dev/shm by default) instead: `inputs` (paths relative to
    `cwd`, all of it by default) are copied in first and `outputs` copied back after. The old 32-bit compilers need that:
    a Windows drive's file IDs don't fit in their inode numbers, so every file they look up there fails with "Value too large for defined data type".

    A return code of SETUP_FAILED is the script's own: a folder it couldn't enter, or a copy that failed."""
    q, here = shlex.quote, path(cwd)
    if outputs is None:
        body = f"cd {q(here)} || exit {SETUP_FAILED}\nexec {shlex.join(argv)}\n"
    else:
        stage = stage or stage_dir()
        lines = [f"rm -rf {q(stage)} && mkdir -p {q(stage)} || exit {SETUP_FAILED}", f"trap {q('rm -rf ' + q(stage))} EXIT"]
        for i in inputs if inputs is not None else ["."]:
            into = posixpath.join(stage, posixpath.dirname(i))
            lines.append(f"mkdir -p {q(into)} && cp -R {q(posixpath.join(here, i))} {q(into + '/')} || exit {SETUP_FAILED}")
        lines += [f"mkdir -p {q(posixpath.join(stage, posixpath.dirname(o)))} || exit {SETUP_FAILED}" for o in outputs]
        lines += [f"cd {q(stage)} || exit {SETUP_FAILED}", shlex.join(argv), "rc=$?"]
        lines += [f"[ ! -e {q(o)} ] || cp {q(o)} {q(posixpath.join(here, o))} || rc={SETUP_FAILED}" for o in outputs]
        body = "\n".join([*lines, 'exit "$rc"', ""])
    fd, script = tempfile.mkstemp(prefix="decomp-wsl-", suffix=".sh", dir=cwd if outputs is None else None)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body.encode())  # LF line ends, whatever the platform
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        if check_cancel is None and outputs is None:
            res = subprocess.run([exe() or "wsl", "-e", "sh", path(script)], capture_output=True, timeout=timeout,
                                 stdin=subprocess.DEVNULL, creationflags=flags)
        else:
            # a copy in WSL's memory goes this way without a check too: one stopped at its time limit must not stay there
            res = _cancellable_script(script, timeout, flags, check_cancel or (lambda: None), stage)
    finally:
        os.unlink(script)
    return subprocess.CompletedProcess(res.args, res.returncode, _text(res.stdout), _text(res.stderr))


def _cancellable_script(script: str, timeout: float, flags: int, check,
                        stage: str | None = None) -> subprocess.CompletedProcess:
    """Stop the Linux process group too: killing wsl.exe alone can leave its compiler running. `stage` is removed from
    out here, as a script that's killed doesn't run its own trap."""
    from .hostenv import stop_process_tree

    marker = Path(script + ".cancel")
    # The watcher lives outside the command's session, so cancellation kills its children as well.
    clean = f"rm -rf {shlex.quote(stage)}\n" if stage else ""
    wrapper = (f"setsid sh {shlex.quote(path(script))} &\nchild=$!\n"
               f"(while kill -0 \"$child\" 2>/dev/null; do\n"
               f"  if [ -e {shlex.quote(path(marker))} ]; then /bin/kill -KILL -- -\"$child\" 2>/dev/null && exit; fi\n"
               # (its `sleep` outlives it: with the command's output open, each run ended up to 0.1 s late)
               "  sleep 0.1\ndone) >/dev/null 2>&1 &\nwatcher=$!\n"
               "wait \"$child\"\nrc=$?\nkill \"$watcher\" 2>/dev/null\nwait \"$watcher\" 2>/dev/null\n"
               f"{clean}exit \"$rc\"\n")
    check()
    proc = subprocess.Popen([exe() or "wsl", "-e", "sh", "-c", wrapper], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, creationflags=flags)
    started = time.monotonic()
    try:
        while True:
            check()
            try:
                stdout, stderr = proc.communicate(timeout=0.1)
                return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                if time.monotonic() - started >= timeout:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
    except BaseException:
        marker.touch()
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            stop_process_tree(proc)
        raise
    finally:
        marker.unlink(missing_ok=True)


# ------------------------------------------------------------------ 32-bit programs without a 32-bit system

def is_dynamic_i386(p: Path) -> bool:
    """An i386 ELF program that needs the 32-bit loader (/lib/ld-linux.so.2, missing from most WSL systems)."""
    try:
        with open(p, "rb") as f:
            head = f.read(52)
            if len(head) < 52 or head[:4] != b"\x7fELF" or head[4] != 1 or int.from_bytes(head[18:20], "little") != 3:
                return False
            phoff, phentsize, phnum = (int.from_bytes(head[28:32], "little"), int.from_bytes(head[42:44], "little"),
                                       int.from_bytes(head[44:46], "little"))
            for i in range(phnum):
                f.seek(phoff + i * phentsize)
                if int.from_bytes(f.read(4), "little") == 3:  # PT_INTERP
                    return True
    except OSError:
        return False
    return False


def wrap_i386(tree: Path, runtime: str) -> int:
    """Make every dynamic i386 program in `tree` start through the pinned 32-bit loader in `runtime` (a WSL path):
    each becomes `<name>.i386`, and `<name>` a script that runs it with that loader and its libraries. The program
    still sees its own path as argv[0], so GCC finds its passes next to itself. Returns how many were wrapped."""
    n = 0
    loader, libs = shlex.quote(f"{runtime}/ld-linux.so.2"), shlex.quote(runtime)
    for p in sorted(tree.rglob("*")):
        if p.is_file() and not p.is_symlink() and p.suffix != ".i386" and is_dynamic_i386(p):
            real = p.with_name(p.name + ".i386")
            p.replace(real)
            p.write_bytes(f'#!/bin/sh\nexec {loader} --library-path {libs} --argv0 "$0" "$0.i386" "$@"\n'.encode())
            os.chmod(p, 0o755)
            os.chmod(real, 0o755)
            n += 1
    return n
