"""Observe one trusted Python run before translation. Never load a Blood library here."""
import builtins
import hashlib
from importlib.machinery import SourceFileLoader
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType


MAX_ROWS = 32
MAX_ROW_BYTES = 192 * 1024
SAFE = (1 << 53) - 1


class Refused(Exception):
    """A fixed diagnostic safe to print without exposing workload arguments."""


def scalar(x, *, argument=False):
    if type(x) is bool or type(x) in (int, float) and abs(x) <= SAFE:
        return x
    if type(x) is str and len(x) <= MAX_ROW_BYTES:
        return x
    if argument and type(x) is bytes and len(x) <= MAX_ROW_BYTES:
        return list(x)
    raise Refused("unsupported or out-of-range Python call value")


def encode(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()


class Observer:
    def __init__(self, source, name, line):
        self.source, self.name, self.line = str(source), name, line
        self.calls = 0
        self.samples = {}
        self.truncated = False
        self.code = self.active = self.error = None

    def remember(self, args, result):
        if sum(len(x) for x in args if type(x) in (str, bytes)) > MAX_ROW_BYTES:
            raise Refused("Python arguments exceed the call capture limit")
        signature = tuple(map(type, args)), type(result)
        if self.calls and self.signature != signature:
            raise Refused("Python argument or result type changed between calls")
        self.signature = signature
        # Canonical argument bytes retain e.g. the distinction between -0.0 and 0.0.
        token = encode([scalar(x, argument=True) for x in args])
        answer = encode(scalar(result))
        if len(token) + len(answer) > MAX_ROW_BYTES:
            raise Refused("Python call exceeds the capture limit")
        if token in self.samples:
            if self.samples[token][1] != answer:
                raise Refused("unstable Python result for a repeated input")
        else:
            self.samples[token] = args, answer, hashlib.sha256(token).digest()
        if not self.calls:
            self.first = self.low = self.high = token
        self.calls += 1
        if args < self.samples[self.low][0]:
            self.low = token
        if args > self.samples[self.high][0]:
            self.high = token
        if len(self.samples) > MAX_ROWS:
            # Keep the first, latest and lexicographic extrema. Fill remaining
            # slots by deterministic digest order, independent of Python's hash seed.
            protected = {self.first, self.low, self.high, token}
            drop = max(self.samples.keys() - protected, key=lambda k: (self.samples[k][2], k))
            del self.samples[drop]
            self.truncated = True

    def __call__(self, frame, event, result):
        if self.error:
            return
        if frame is self.active and event == "return":
            self.active = None
            try:
                self.remember(self.args, result)
            except Refused as exc:
                self.error = str(exc)
            except (TypeError, ValueError):
                self.error = "Python call cannot be represented in JSON"
            return
        # Recursive calls are internal to the replacement, not extra crossings.
        if self.active is not None or event != "call":
            return
        code = frame.f_code
        if code is not self.code:
            if (code.co_qualname != self.name or code.co_firstlineno != self.line
                    or os.path.abspath(code.co_filename) != self.source):
                return
            flags = (inspect.CO_VARARGS | inspect.CO_VARKEYWORDS | inspect.CO_GENERATOR
                     | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR)
            if self.code is not None or code.co_kwonlyargcount or code.co_flags & flags:
                self.error = "unexpected Python function signature or binding"
                return
            self.code = code
            self.names = code.co_varnames[:code.co_argcount]
        self.active = frame
        local = frame.f_locals
        self.args = tuple(local[name] for name in self.names)

    def report(self):
        if self.error or self.active is not None or not self.calls:
            raise Refused(self.error or "no complete calls to the selected Python function")
        rows = [dict(args=json.loads(k), value=json.loads(v)) for k, (_, v, _) in self.samples.items()]
        return dict(version=1, calls=self.calls, rows=rows, truncated=self.truncated,
                    distinct_lower_bound=len(rows) + int(self.truncated))


def absolute(name):
    path = Path(os.path.abspath(name))
    if sys.platform == "darwin" and path.parts[1:2] in (("tmp",), ("var",)):
        alias = Path("/") / path.parts[1]
        if alias.is_symlink() and alias.resolve() == Path("/private") / alias.name:
            path = Path("/private") / path.relative_to("/")
    return path


def project_file(name):
    path = absolute(name)
    if (not path.is_relative_to(Path.cwd()) or path.resolve() != path or not path.is_file()
            or any(part.startswith(".env") for part in path.parts)):
        raise Refused("expected a local Python source file")
    return path


def main():
    target = absolute(os.environ.pop("BA_TRACE_PATH"))
    if (target.is_symlink() or target.exists() or target.parent.resolve() != target.parent
            or not target.parent.is_dir() or any(p.startswith(".env") for p in target.parts)):
        raise Refused("expected a fresh trace file")
    source, entry = project_file(sys.argv[1]), project_file(sys.argv[4])
    observer = Observer(source, sys.argv[2], int(sys.argv[3]))
    if not observer.name.isidentifier() or observer.line < 1:
        raise Refused("expected a function name and positive source line")
    original = {path: path.read_bytes() for path in {source, entry}}
    sys.dont_write_bytecode = True
    sys.orig_argv = sys.orig_argv[:-len(sys.argv)] + sys.argv[4:]
    sys.argv = sys.argv[4:]
    if not sys.flags.safe_path:
        sys.path[0] = str(entry.parent)
    app = sys.modules["__main__"] = ModuleType("__main__")
    app.__file__ = os.path.join(os.getcwd(), sys.argv[0])
    app.__loader__ = SourceFileLoader("__main__", app.__file__)
    app.__builtins__ = builtins
    app.__cached__ = None
    code = compile(original[entry], app.__file__, "exec")
    sys.setprofile(observer)
    try:
        exec(code, vars(app))
    except SystemExit as exc:
        if exc.code is not None and (not isinstance(exc.code, int) or exc.code != 0):
            raise SystemExit(int(exc.code) if isinstance(exc.code, int) else 1) from None
    finally:
        complete = sys.getprofile() is observer
        sys.setprofile(None)
    if not complete or any(project_file(path).read_bytes() != raw for path, raw in original.items()):
        raise Refused("Python tracing or source changed during capture")
    data = encode(observer.report())
    # Publish only after a complete run. The link cannot replace another file.
    with tempfile.NamedTemporaryFile(dir=target.parent) as temp:
        temp.write(data)
        temp.flush()
        os.link(temp.name, target)


if __name__ == "__main__":
    try:
        main()
    except Refused as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit("Python call capture failed") from None
