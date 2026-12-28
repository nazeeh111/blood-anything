"""The supported, language-independent subset uses standard Python AST nodes.

Front ends return one Function per top-level function including refusals.
The emitter validates types and control flow. It never evaluates the AST.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import NamedTuple


class Value(NamedTuple):
    code: str
    kind: str


@dataclass
class Function:
    name: str
    params: list[tuple[str, str]]
    result: str
    body: list[ast.stmt]
    line: int
    reason: str = ""
    public: bool = True
    origin: str = ""

    @classmethod
    def blocked(cls, name: str, line: int, reason: str) -> Function:
        return cls(name, [], "", [], line, reason=reason)
