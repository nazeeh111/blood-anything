"""One bounded, fresh POSIX process per input. No implicit shell or retry."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Timer
from time import perf_counter_ns

from .core import (LIMIT, Problem, argv, b64, digest, parse, require, wire)


def _stop(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except PermissionError:
        # Some macOS runners permit signalling a direct child only.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def spawn(cmd, cwd, data=b"", *, env=None, timeout=30.0, limit=LIMIT):
    require(0 < timeout <= 3600, "timeout must be between 0 and 3600 seconds")
    require(len(data) <= limit, "input exceeds byte limit")
    argv(cmd)
    captures = [bytearray(), bytearray()]
    expired = []
    with TemporaryFile() as stdin, selectors.DefaultSelector() as selector:
        stdin.write(data)
        stdin.seek(0)
        start = perf_counter_ns()
        try:
            child = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, cwd=cwd, env=env,
                                     start_new_session=True)
        except OSError as exc:
            raise Problem(f"cannot start {cmd[0]}: {exc}") from exc

        def abort():
            expired.append(True)
            _stop(child.pid)

        timer = Timer(timeout, abort)
        timer.daemon = True
        timer.start()
        try:
            selector.register(child.stdout, selectors.EVENT_READ, captures[0])
            selector.register(child.stderr, selectors.EVENT_READ, captures[1])
            while selector.get_map():
                if expired:
                    raise Problem(f"timeout after {timeout:g}s running {cmd[0]}")
                for entry, _ in selector.select(0.1):
                    chunk = os.read(entry.fd, 65536)
                    if not chunk:
                        selector.unregister(entry.fd)
                    else:
                        entry.data.extend(chunk)
                        require(len(entry.data) <= limit, f"{cmd[0]} exceeded output limit")
            _, status, usage = os.wait4(child.pid, 0)
            duration = perf_counter_ns() - start
            child.returncode = os.waitstatus_to_exitcode(status)
        finally:
            timer.cancel()
            if child.returncode is None:
                _stop(child.pid)
                child.wait()
            child.stdout.close()
            child.stderr.close()
        require(not expired, f"timeout after {timeout:g}s running {cmd[0]}")
    if child.returncode < 0:
        raise Problem(f"{cmd[0]} stopped by signal {-child.returncode} (possible trap)")
    rss = usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    return bytes(captures[0]), bytes(captures[1]), child.returncode, duration, rss, round((usage.ru_utime + usage.ru_stime) * 1e9)


def checked(cmd, cwd, *, timeout=300, env=None, data=b""):
    out, err, code, _, _, _ = spawn(cmd, cwd, data, timeout=timeout, env=env)
    # Older releases can warn and build another checkout. 0.0.26 refuses it.
    # Give agents the same safe recovery without exposing either local path.
    if any(b"BLOOD_DB " in line and b"belongs to workspace" in line for line in err.splitlines()):
        raise Problem("BLOOD_DB belongs to another workspace. Unset it or select a store for this port.")
    if code:
        message = (err + out).decode(errors="replace").strip()
        raise Problem(f"{cmd[0]} exited {code}\n{message[:3500]}")
    return out.decode(errors="replace").strip()


def effects(folder):
    result = {}
    total = 0
    require(folder.is_dir() and not folder.is_symlink(), "effect directory was removed or replaced")
    for file in sorted(folder.rglob("*")):
        require(not file.is_symlink(), "effect symlinks are unsupported")
        name = file.relative_to(folder).as_posix()
        require(len(result) < 1024, "too many effect files")
        if file.is_dir():
            result[name] = {"kind": "directory", "mode": file.stat().st_mode & 0o777}
        else:
            require(file.is_file(), "effect special files are unsupported")
            total += file.stat().st_size
            require(total <= LIMIT, "effects exceed byte limit")
            result[name] = {"sha256": digest(file.read_bytes()),
                            "mode": file.stat().st_mode & 0o777}
    return result


def payload(value, protocol):
    from .core import un64
    if protocol == "argv":
        # Keep argument boundaries (including empty words) in the evidence.
        require(isinstance(value, list) and all(isinstance(s, str) and "\0" not in s for s in value),
                "argv input must be an array of strings without NUL")
        try:
            data = wire(value)
        except UnicodeEncodeError as exc:
            raise Problem("argv input must contain valid Unicode") from exc
        require(len(data) <= LIMIT, "argv input exceeds byte limit")
        return data
    if protocol == "json":
        return wire(value) + b"\n"
    if isinstance(value, str):
        return value.encode()
    require(isinstance(value, dict) and set(value) == {"base64"},
            "stdio input must be text or a base64 object")
    return un64(value["base64"])


def observe(cmd, root, value, protocol, *, timeout=30, extra=None, witness=None,
            scratch=False, allowed=(0,)):
    start = perf_counter_ns()
    data = payload(value, protocol)
    stdin = data
    if protocol == "argv":
        cmd = [*argv(cmd), *value]
        stdin = b""
    encode = perf_counter_ns() - start
    with TemporaryDirectory(prefix="blood-anything-") as temp:
        folder = Path(temp) / "effects"
        folder.mkdir()
        receipt = Path(temp) / "calls"
        env = {k: v for k, v in os.environ.items() if not k.startswith("BA_")}
        env.update(BA_EFFECTS=str(folder), PYTHONDONTWRITEBYTECODE="1")
        if extra:
            env.update(extra)
        if witness:
            env["BA_WITNESS"] = str(receipt)
        out, err, code, duration, rss, cpu = spawn(
            cmd, folder if scratch else root, stdin, env=env, timeout=timeout)
        require(code in allowed, f"{cmd[0]} exited {code}: {err[:450].decode(errors='replace')}")
        calls = None
        if witness:
            require(receipt.is_file() and not receipt.is_symlink(),
                    "no Blood calls observed (silent fallback or wrong bridge)")
            calls = parse(receipt.read_bytes(), "bridge receipt")
            require(isinstance(calls, dict) and calls.get("id") == witness
                    and type(calls.get("calls")) is int and calls["calls"] > 0
                    and calls.get("traps") == 0,
                    "bridge trapped or ran the wrong artifact")
        start = perf_counter_ns()
        answer = parse(out, "stdout") if protocol == "json" else b64(out)
        decode = perf_counter_ns() - start
        outcome = {"exit": code, "stderr": b64(err), "stdout": answer,
                   "files": effects(folder)}
        metrics = dict(wall_ns=duration, cpu_ns=cpu, max_rss_bytes=rss, encode_ns=encode, decode_ns=decode,
                       input_bytes=len(data), output_bytes=len(out))
        if calls:
            metrics["bridge"] = calls
        return outcome, metrics
