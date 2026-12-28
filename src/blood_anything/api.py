"""Load pure Python functions and their verified native translations in process."""
from __future__ import annotations

from functools import wraps
from inspect import Parameter, signature
from pathlib import Path
from types import SimpleNamespace

from .core import argv, digest, load, parse, require, within
from .runtime.call import module, native_call, scalar, text
from .session import Session


def _module(path, sha, imports=None):
    data = path.read_bytes()
    require(digest(data) == sha, f"{path.name} changed, verify again")
    return module(path, data, imports)


def _bind(original, name, fn, bridge, mode, report):
    sig = signature(original)
    params = fn["params"]
    require(len(sig.parameters) == len(params) and all(
        p.kind in (Parameter.POSITIONAL_ONLY, Parameter.POSITIONAL_OR_KEYWORD)
        and p.default is Parameter.empty for p in sig.parameters.values()),
        f"{name} requires positional parameters without defaults or variadic arguments")
    call = original
    if bridge is not None:
        def mismatch(event):
            report({"function": name, **event})

        candidate = native_call(params, bridge.exports[fn["symbol"]])
        call = bridge.route(original, candidate, mode, mismatch)

    @wraps(original)
    def invoke(*args, **kwargs):
        if kwargs or len(args) != len(params):
            args = sig.bind(*args, **kwargs).args
        for kind, value in zip(params, args):
            if kind == "str":
                text(value)
            elif kind == "bytes":
                if type(value) is not bytes:
                    raise TypeError(f"{name} expects immutable bytes")
            else:
                scalar(kind, value)
        return call(*args)

    return invoke


def load_port(plan: str | Path, *, mode="original", report=None) -> SimpleNamespace:
    """Load the exports of a trusted Python translation plan.

    The source module runs once at load time. Use pure functions with scalar
    arguments, Unicode strings or immutable bytes. Shadow returns the original
    result and sends differences and native errors to a nonthrowing reporter.
    Shadow and blood audit the saved native build once when loading. Reload
    after changes. Original needs only the plan, spec and source.
    """
    require(mode in ("original", "shadow", "blood"), "expected original, shadow or blood")
    require(mode != "shadow" or callable(report), "shadow mode requires a mismatch reporter")
    path = Path(plan).resolve()
    # Rollback must work even if the entire build and evidence directory is gone.
    session = None if mode == "original" else Session.from_path(path)
    config = session.plan if session else load(path)
    require(isinstance(config, dict) and config.get("version") == 1, "expected a version 1 plan")
    command = argv(config.get("original"))
    require(config.get("protocol") == "json" and len(command) >= 4 and command[2] == "original"
            and Path(command[1]).name == "call.py", "expected a generated Python translation plan")
    spec_name = str(Path(command[1]).with_name("spec.json"))
    require(config.get("sources") == [spec_name], "expected a tracked Python translation spec")
    spec_path = within(path.parent, spec_name)
    data = spec_path.read_bytes()
    spec = parse(data, "translation spec")
    require(isinstance(spec, dict) and spec.get("language") == "python", "expected a Python translation")
    source = (spec_path.parent / spec["source"]).resolve()
    require(source == (path.parent / command[3]).resolve() and source.suffix == ".py"
            and not source.name.startswith(".env"), "wrong Python source")
    imports = {(spec_path.parent / name).resolve(): sha for name, sha in spec.get("imports", {}).items()}
    require(sorted(imports) == [(path.parent / name).resolve() for name in command[4:]],
            "Python imports differ from the plan")

    bridge = None
    if session:
        evidence = session.audit()
        require("native" in evidence["targets"] and session.port["kind"] == "library"
                and session.port["adapters"]["native"] == [*command[:2], "blood"],
                "verify the native target first")
        require(digest(data) == evidence["original"]["sources"][spec_name],
                "translation spec changed")
        abi = evidence["build"]
        sampled = {row["input"]["function"] for row in evidence["observations"]
                   if row["expected"]["exit"] == 0}
        for name, fn in spec["functions"].items():
            require(name in sampled, f"no verified inputs for {name}")
            params = ["bytes" if kind == "str" else kind for kind in fn["params"]]
            require(abi["exports"].get(fn["symbol"]) ==
                    {"args": params, "result": fn["result"]}, f"wrong native ABI for {name}")
        build = within(session.root, evidence["directory"])
        bridge = _module(build / "native.py", abi["artifacts"]["native.py"])

    original = _module(source, spec["source_sha256"], imports)
    return SimpleNamespace(**{
        name: _bind(getattr(original, fn["origin"]), name, fn, bridge, mode, report)
        for name, fn in spec["functions"].items()
    })
