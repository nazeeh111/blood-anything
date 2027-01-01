"""Rust names that a source module can bind in place of built-in types."""
from __future__ import annotations

from .translate_tokens import Token

_TYPES = {"bool", "f32", "f64", "str", "Option", "Result"} | {
    f"{sign}{bits}" for sign in "iu" for bits in (8, 16, 32, 64, 128, "size")
}


def shadowed_types(header: list[Token], body: list[Token] | None) -> set[str]:
    """Collect possible aliases before checking any function, including forward uses."""
    kind = header[0].text
    if kind == "crate":
        # The item reader has consumed 'extern'. The final name binds the
        # crate, including after 'as' and the raw identifier prefix r#.
        return _TYPES.intersection({header[-1].text})
    if kind == "use":
        words = [t.text for t in header[1:] + (body or [])]
        if "*" in words:
            return _TYPES.copy()  # No symbol table for the imported module.
        # Only import leaves bind names. Grouped paths can import the parent
        # itself using `self`, and `as` moves the binding to its alias.
        return {word for word, tail in zip(words, words[1:] + [","])
                if word in _TYPES and (tail in {",", "}"} or tail == "::" and "self" in words)}
    if kind in {"type", "struct", "enum", "union", "trait", "mod"}:
        raw = [t.text for t in header[1:3]] == ["r", "#"]
        return {t.text for t in (header[3:4] if raw else header[1:2]) if t.text in _TYPES}
    return set()
