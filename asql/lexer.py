"""Tokenizer for ASQL.

ASQL never parses SQL expressions. It only needs to know where strings,
comments, identifiers and parentheses are, so that it can find statements,
table references and constant names without being fooled by text inside a
string or a comment. Joining the tokens back together gives the exact source.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional


class AsqlError(Exception):
    def __init__(self, message: str, file: Optional[str] = None, line: Optional[int] = None):
        self.message = message
        self.file = file
        self.line = line
        super().__init__(message)

    def __str__(self) -> str:
        if self.file and self.line:
            return "%s:%d: %s" % (self.file, self.line, self.message)
        if self.file:
            return "%s: %s" % (self.file, self.message)
        return self.message


_REST = r"""
    |(?P<number>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)
    |(?P<ident>[^\W\d][\w$]*)
    |(?P<op>::|<=|>=|<>|!=|\|\||->>|->|=>|:=|[-+*/%<>=!~^&|])
"""

_TOKEN_RE = re.compile(
    r"""
     (?P<ws>\s+)
    |(?P<comment>--[^\n]*|/\*.*?\*/)
    |(?P<string>'(?:[^']|'')*')
    |(?P<qident>"(?:[^"]|"")*"|`[^`]*`)
    """ + _REST + r"""
    |(?P<punct>[(),;.\[\]{}:?@$\#\\])
    """,
    re.X | re.S,
)

# Postgres and DuckDB also have $$dollar quoted$$ and $tag$...$tag$ text, and Postgres has
# E'it\'s' where a backslash escapes. A ; inside either must not end the statement.
_DOLLAR_RE = re.compile(
    r"""
     (?P<ws>\s+)
    |(?P<comment>--[^\n]*|/\*.*?\*/)
    |(?P<string>\$(?P<tag>[^\W\d]\w*|)\$.*?\$(?P=tag)\$|[eE]'(?:[^'\\]|\\.|'')*'|'(?:[^']|'')*')
    |(?P<qident>"(?:[^"]|"")*"|`[^`]*`)
    """ + _REST + r"""
    |(?P<punct>[(),;.\[\]{}:?@$\#\\])
    """,
    re.X | re.S,
)

# BigQuery writes text its own way: a backslash escapes ('it\'s'), "double quotes" and
# triple quotes are text too, only `backticks` quote a name, and # starts a comment.
_BIGQUERY_RE = re.compile(
    r"""
     (?P<ws>\s+)
    |(?P<comment>--[^\n]*|\#[^\n]*|/\*.*?\*/)
    |(?P<string>'''(?:[^\\]|\\.)*?'''|\"\"\"(?:[^\\]|\\.)*?\"\"\"|'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*")
    |(?P<qident>`(?:[^`\\]|\\.)*`)
    """ + _REST + r"""
    |(?P<punct>[(),;.\[\]{}:?@$\\])
    """,
    re.X | re.S,
)

_PATTERNS = {"bigquery": _BIGQUERY_RE, "postgres": _DOLLAR_RE, "duckdb": _DOLLAR_RE}


@dataclass
class Token:
    kind: str  # ws, comment, string, qident, number, ident, op, punct
    text: str
    line: int
    col: int = 1

    @property
    def is_sig(self) -> bool:
        return self.kind not in ("ws", "comment")

    @property
    def kw(self) -> Optional[str]:
        """Upper-cased text for a bare word, None for everything else."""
        return self.text.upper() if self.kind == "ident" else None

    def is_punct(self, text: str) -> bool:
        return self.kind == "punct" and self.text == text


def tokenize(src: str, file: Optional[str] = None, line: int = 1, dialect: str = "") -> List[Token]:
    """`dialect` matters only for how text is quoted (see _BIGQUERY_RE and _DOLLAR_RE)."""
    pattern = _PATTERNS.get(dialect, _TOKEN_RE)
    tokens: List[Token] = []
    pos, n = 0, len(src)
    line_start = 0
    while pos < n:
        m = pattern.match(src, pos)
        if not m:
            ch = src[pos]
            if ch == "'" or (ch == '"' and pattern is _BIGQUERY_RE):
                what = "string is never closed"
            elif ch in '"`':
                what = "quoted name is never closed"
            else:
                what = "unexpected character %r" % ch
            raise AsqlError(what, file, line)
        text = m.group()
        if text == "/" and src.startswith("/*", pos):
            raise AsqlError("comment is never closed", file, line)
        kind = m.lastgroup if m.lastgroup != "tag" else "string"
        if kind == "punct" and text == "$" and pattern is _DOLLAR_RE and re.match(r"\$(?:[^\W\d]\w*)?\$", src[pos:]):
            raise AsqlError("string is never closed", file, line)
        tokens.append(Token(kind, text, line, pos - line_start + 1))
        if "\n" in text:
            line += text.count("\n")
            line_start = pos + text.rindex("\n") + 1
        pos = m.end()
    return tokens


def source(tokens: List[Token]) -> str:
    return "".join(t.text for t in tokens)
