"""Single-token mutation candidates for executable Blood function bodies."""
from __future__ import annotations

import re
from collections.abc import Collection, Iterator
from typing import NamedTuple


class Site(NamedTuple):
    offset: int
    line: int
    column: int
    before: str
    after: str


_FLIP = {
    "==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">",
    "+": "-", "-": "+", "*": "+", "/": "*", "%": "/",
    "true": "false", "false": "true",
}

_TOKEN = re.compile(
    r"\s+|//[^\r\n]*|/\*|"
    r"0[xXbBoO]\w+|\d[\d_]*(?:\.\d[\d_]*)?(?:[Ee][+-]?[\d_]+)?\w*|\w+|"
    r'"""|<<=?|>>=?|=>|->|\.\.=|\.\.|[-+*/%!=<>]=|&&|\|\||.'
)
_COMMENT = re.compile(r"/\*|\*/")


def _tokens(source):
    """Keep original character positions, including CRLF and non-ASCII text."""
    pos = 0
    while pos < len(source):
        match = _TOKEN.match(source, pos)
        word, start, pos = match[0], pos, match.end()
        if word.isspace() or word.startswith("//"):
            continue
        if word == "/*":
            depth = 1
            for marker in _COMMENT.finditer(source, pos):
                depth += 1 if marker[0] == "/*" else -1
                if depth == 0:
                    pos = marker.end()
                    break
            else:
                return
            continue
        if word in {'"', '"""', "'", "`"}:
            while pos < len(source) and not source.startswith(word, pos):
                pos += 2 if source[pos] == "\\" else 1
            pos += len(word)
        yield start, word


def _groups(words):
    """Index balanced groups. Treat paired angle brackets in type paths as generics."""
    pairs, stack, angles = {}, [], []
    closes = {"(": ")", "[": "]", "{": "}"}
    for i, word in enumerate(words):
        if word in closes:
            stack.append(i)
        elif word in closes.values():
            if not stack or closes[words[stack[-1]]] != word:
                return {}
            pairs[stack.pop()] = i
        if word == "<":
            angles.append(i)
        elif word in (">", ">>", ">=", ">>="):
            for _ in word.rstrip("="):
                if angles:
                    pairs[angles.pop()] = i
        elif word not in {".", ",", "[", "]", "(", ")", "?", "->"} and not word.isidentifier():
            angles.clear()
    return pairs


def _expressions(words, pairs, symbols):
    # Skip test blocks, metadata, signatures, capability sets and assertions.
    i, end, header = 0, 0, ""
    while i < len(words):
        word = words[i]
        if i >= end:
            if word == "fn" and i + 1 < len(words):
                header = word if symbols is None or words[i + 1] in symbols else ""
            if word == "{" and header and words[i - 1] not in {"needs", "fails"}:
                end = pairs.get(i, i)
                header = ""
            else:
                i = pairs.get(i, i)
        elif word in {"while", "loop", "for"}:
            header = word
        elif header:
            if word == "{":
                # Retain bounded for-loop bodies. Avoid changing termination.
                if header != "for":
                    i = pairs.get(i, end)
                header = ""
            else:
                i = pairs.get(i, i)
        elif word in {"@", "assert"}:
            opening = i + (2 if word == "@" else 1)
            if opening < end and words[opening] == "(":
                i = pairs.get(opening, end)
        elif word == "<" and i in pairs:
            i = pairs[i]
        elif word in _FLIP:
            prev = words[i - 1]
            if word in {"true", "false"}:
                if words[i + 1] != "=>":
                    yield i
            elif prev in {")", "]", "?", '"', "'"} or (
                (prev.isidentifier() or prev[0].isdigit()) and
                prev not in {"return", "if", "else", "break", "match", "in"}
            ):
                yield i
        i += 1


def sites(source: str, *, symbols: Collection[str] | None = None) -> Iterator[Site]:
    """Yield candidates in selected functions. Offsets count code points from zero."""
    # Keep offsets stable while also accepting files with lone carriage returns.
    source = source.replace("\r\n", " \n").replace("\r", "\n")
    tokens = list(_tokens(source))
    words = [word for _, word in tokens]
    line, start, previous = 1, 0, 0
    for i in _expressions(words, _groups(words), symbols):
        offset, word = tokens[i]
        # A leading sign may start a new expression after a previous statement.
        if word in {"-", "+"} and "\n" in source[tokens[i - 1][0]:offset]:
            continue
        if breaks := source.count("\n", previous, offset):
            line += breaks
            start = source.rfind("\n", previous, offset) + 1
        previous = offset
        yield Site(offset, line, offset - start + 1, word, _FLIP[word])
