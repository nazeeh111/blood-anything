"""Translate one agent-provided source value without loading a user project."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from .core import Problem, require, wire
from .translate import lower


_SUFFIX = {"python": ".py", "ruby": ".rb", "javascript": ".mjs", "typescript": ".mts",
           "rust": ".rs", "go": ".go", "c": ".c", "cpp": ".cpp"}
LANGUAGES = tuple(_SUFFIX)
MAX_SOURCE_BYTES = 64 * 1024
MAX_EXAMPLE_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 256 * 1024


def snippet(source: str, language: str, *, functions=(), app=False, examples=None) -> dict:
    """Return a static translation and its generated files, never an execution verdict."""
    require(isinstance(language, str) and language in _SUFFIX,
            "choose a language from " + ", ".join(LANGUAGES))
    require(type(app) is bool, "app must be a boolean")
    require(isinstance(functions, (list, tuple)) and
            all(isinstance(name, str) and name.isidentifier() for name in functions),
            "functions must be a list of identifiers")
    require(sum(len(name) for name in functions) <= MAX_SOURCE_BYTES and len(wire(functions)) <= MAX_SOURCE_BYTES,
            "function selection exceeds 64 KiB, select fewer names")
    require(isinstance(source, str) and source.strip() and "\0" not in source,
            "expected nonempty source text without NUL bytes")
    try:
        data = source.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise Problem("expected Unicode source without unpaired surrogates") from exc
    require(len(data) <= MAX_SOURCE_BYTES, "source exceeds 64 KiB, use a file or a smaller snippet")

    if examples is not None:
        require(not app, "examples are for library functions, omit app")
        require(isinstance(examples, list) and examples, "examples must be a nonempty list of call batches")
        try:
            size = len(wire(examples))
        except (TypeError, ValueError, RecursionError) as exc:
            raise Problem("examples must contain valid JSON values") from exc
        require(size <= MAX_EXAMPLE_BYTES, "examples exceed 64 KiB, send fewer rows")
        for index, batch in enumerate(examples, 1):
            name = batch.get("function") if isinstance(batch, dict) else None
            require(isinstance(name, str) and name.isidentifier(),
                    f"example batch {index} requires a function identifier")

    try:
        with TemporaryDirectory(prefix="ba-snippet-") as tmp:
            path = Path(tmp) / ("snippet" + _SUFFIX[language])
            out = path.parent / "translated"
            path.write_bytes(data)
            try:
                _, units, report = lower(path, out, functions=functions, app=app, custom=examples)
            except Problem as exc:
                # Keep the location of invalid input without echoing an unverified function name.
                name, _, detail = str(exc).partition(" ")
                if examples and detail.startswith(("batch ", "row ")) and any(
                        b["function"] == name for b in examples):
                    raise Problem("example " + detail) from None
                raise
            if examples is not None:
                exports = {name for _, _, table in units for name in table}
                for index, batch in enumerate(examples, 1):
                    require(batch["function"] in exports,
                            f"example batch {index} needs a selected, translatable function with compatible arguments")
            del report["source_root"]
            report["code"] = {name: (out / "port" / name).read_bytes().decode("utf-8")
                              for name in report.get("sources", {})}
    except OSError as exc:
        raise Problem(f"temporary translation workspace unavailable: {exc.strerror}") from exc
    require(len(wire(report)) <= MAX_RESPONSE_BYTES,
            "translation exceeds 256 KiB, select fewer functions or use file translation")
    return report
