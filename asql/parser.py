"""Statement-level parser: USE, LET, CONST, BUILD, EXPECT, PERSIST and the final query."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .lexer import AsqlError, Token, source, tokenize


@dataclass
class Use:
    path: Tuple[str, ...]
    alias: Optional[str]  # None when star
    star: bool
    line: int
    word: str = "USE"  # as written: USE or IMPORT, which mean the same


@dataclass
class Decl:
    kind: str  # "let" | "const"
    name: str  # as written
    key: str  # lower-cased, used for lookups
    body: List[Token]
    line: int
    text: str  # the whole statement as written
    version: int = 0
    index: int = 0
    params: Optional[List[str]] = None  # LET f(a, b) AS ...
    type: Optional[str] = None  # CONST n INTEGER = ...


@dataclass
class Build:
    kind: str  # "table" | "view" | "incremental"
    by: Optional[str]
    key: List[str]
    line: int


@dataclass
class Expect:
    kind: str  # "unique" | "not_null" | "rows" | "columns" | "row"
    line: int
    text: str
    cols: List[str] = field(default_factory=list)
    op: str = ""
    number: str = ""
    columns: List[Tuple[str, str]] = field(default_factory=list)
    body: List[Token] = field(default_factory=list)


@dataclass
class Persist:
    """PERSIST name [AFTER a AND b] [DAILY [AT 07:30]] [ON STALE FAIL | WARN | IGNORE]"""
    name: str
    key: str
    after: List[Tuple[str, ...]]
    every: Optional[str]  # "daily", or None when it has no schedule
    at: Optional[int]  # minutes after midnight
    on_stale: Optional[str]  # "fail" | "warn" | "ignore"; None means the project's default
    line: int
    text: str

    def when(self) -> str:
        if not self.every:
            return ""
        return self.every + (" at %02d:%02d" % divmod(self.at, 60) if self.at is not None else "")


@dataclass
class Query:
    tokens: List[Token]
    line: int


def strip(tokens: List[Token]) -> List[Token]:
    a, b = 0, len(tokens)
    while a < b and not tokens[a].is_sig:
        a += 1
    while b > a and not tokens[b - 1].is_sig:
        b -= 1
    return tokens[a:b]


def split_statements(tokens: List[Token], file: Optional[str] = None) -> List[List[Token]]:
    stmts: List[List[Token]] = []
    cur: List[Token] = []
    opened: List[int] = []  # the line of every '(' still open
    for t in tokens:
        if t.kind == "punct":
            if t.text == "(":
                opened.append(t.line)
            elif t.text == ")":
                if not opened:
                    raise AsqlError("')' without a matching '('", file, t.line)
                opened.pop()
            elif t.text == ";" and not opened:
                stmts.append(cur)
                cur = []
                continue
        cur.append(t)
    if opened:
        raise AsqlError("'(' is never closed", file, opened[-1])
    stmts.append(cur)
    return [piece for s in stmts for piece in split_persists(s) if any(t.is_sig for t in piece)]


PERSIST_CLAUSES = ("AFTER", "DAILY", "AT", "ON", "PERSIST")
# What to do when an input was not refreshed. CONTINUE is an older word for WARN.
STALE_WORDS = {"FAIL": "fail", "WARN": "warn", "IGNORE": "ignore", "CONTINUE": "warn"}


def split_persists(tokens: List[Token]) -> List[List[Token]]:
    """PERSIST lines may leave out the ';' before them, so cut a statement where one starts.

    A cut needs PERSIST as the first word on its line, then a name, then a clause
    (or the end), so a column that happens to be called persist is left alone.
    """
    sig = [i for i, t in enumerate(tokens) if t.is_sig]
    cuts = []
    depth = 0
    for n, i in enumerate(sig):
        t = tokens[i]
        if t.is_punct("("):
            depth += 1
        elif t.is_punct(")"):
            depth -= 1
        if n == 0 or depth or t.kw != "PERSIST" or tokens[sig[n - 1]].line == t.line:
            continue
        if n + 1 >= len(sig) or tokens[sig[n + 1]].kind != "ident":
            continue
        if n + 2 < len(sig) and tokens[sig[n + 2]].kw not in PERSIST_CLAUSES:
            continue
        cuts.append(i)
    pieces, start = [], 0
    for i in cuts:
        pieces.append(tokens[start:i])
        start = i
    pieces.append(tokens[start:])
    return pieces


def split_commas(tokens: List[Token]) -> List[List[Token]]:
    """Split on commas that are not inside parentheses."""
    parts: List[List[Token]] = [[]]
    depth = 0
    for t in tokens:
        if t.is_punct("("):
            depth += 1
        elif t.is_punct(")"):
            depth -= 1
        elif t.is_punct(",") and depth == 0:
            parts.append([])
            continue
        parts[-1].append(t)
    return [strip(p) for p in parts]


def unwrap_parens(tokens: List[Token]) -> List[Token]:
    """`( SELECT ... )` -> `SELECT ...`, but leave `(a) UNION (b)` alone."""
    tokens = strip(tokens)
    while tokens and tokens[0].is_punct("("):
        depth = 0
        close = -1
        for i, t in enumerate(tokens):
            if t.is_punct("("):
                depth += 1
            elif t.is_punct(")"):
                depth -= 1
                if depth == 0:
                    close = i
                    break
        if close != len(tokens) - 1:
            break
        tokens = strip(tokens[1:-1])
    return tokens


def _parse_use(stmt: List[Token], file: Optional[str]) -> Use:
    toks = [t for t in stmt if t.is_sig]
    line = toks[0].line
    word = toks[0].kw
    bad = AsqlError("expected: %s a.b.c;  %s a.b.c AS name;  or  %s a.b.*;" % (word, word, word), file, line)
    path: List[str] = []
    star = False
    j = 1
    while True:
        if j >= len(toks) or toks[j].kind != "ident":
            raise bad
        path.append(toks[j].text)
        j += 1
        if j < len(toks) and toks[j].is_punct("."):
            j += 1
            if j < len(toks) and toks[j].text == "*":
                star = True
                j += 1
                break
            continue
        break
    alias = None
    if j < len(toks):
        if star or toks[j].kw != "AS" or j + 2 != len(toks) or toks[j + 1].kind != "ident":
            raise bad
        alias = toks[j + 1].text
    elif not star:
        alias = path[-1]
    return Use(tuple(path), alias, star, line, word)


def _name_list(tokens: List[Token], file, line, what: str, item: str = "column") -> List[str]:
    """`(a, b, c)` -> ["a", "b", "c"]"""
    toks = [t for t in tokens if t.is_sig]
    if len(toks) < 3 or not toks[0].is_punct("(") or not toks[-1].is_punct(")"):
        raise AsqlError("expected: %s (%s, ...)" % (what, item), file, line)
    names = []
    for part in split_commas(toks[1:-1]):
        if len(part) != 1 or part[0].kind not in ("ident", "qident"):
            raise AsqlError("expected: %s (%s, ...)" % (what, item), file, line)
        names.append(part[0].text)
    return names


def _parse_build(stmt: List[Token], file) -> Build:
    toks = [t for t in stmt if t.is_sig]
    line = toks[0].line
    bad = AsqlError("expected: BUILD AS TABLE;  BUILD AS VIEW;  or  "
                    "BUILD AS INCREMENTAL BY column [KEY column, ...];", file, line)
    if len(toks) < 3 or toks[1].kw != "AS":
        raise bad
    kind = toks[2].kw
    if kind in ("TABLE", "VIEW") and len(toks) == 3:
        return Build(kind.lower(), None, [], line)
    if kind != "INCREMENTAL" or len(toks) < 5 or toks[3].kw != "BY" or toks[4].kind != "ident":
        raise bad
    key: List[str] = []
    if len(toks) > 5:
        if toks[5].kw != "KEY":
            raise bad
        for part in split_commas(toks[6:]):
            if len(part) != 1 or part[0].kind != "ident":
                raise bad
            key.append(part[0].text)
        if not key:
            raise bad
    return Build("incremental", toks[4].text, key, line)


def _parse_expect(stmt: List[Token], file) -> Expect:
    stmt = strip(stmt)
    sig = [i for i, t in enumerate(stmt) if t.is_sig]
    toks = [stmt[i] for i in sig]
    line = toks[0].line
    text = source(stmt)
    if len(toks) < 2:
        raise AsqlError("EXPECT needs a condition, e.g. EXPECT amount >= 0;", file, line)
    kw = toks[1].kw
    if kw == "UNIQUE" and not (len(toks) > 2 and toks[2].is_punct("(")):
        raise AsqlError("expected: EXPECT UNIQUE (column, ...);", file, line)
    if kw == "UNIQUE" and len(toks) > 2 and toks[2].is_punct("("):
        return Expect("unique", line, text, cols=_name_list(toks[2:], file, line, "EXPECT UNIQUE"))
    if kw == "NOT" and len(toks) > 3 and toks[2].kw == "NULL" and toks[3].is_punct("("):
        return Expect("not_null", line, text, cols=_name_list(toks[3:], file, line, "EXPECT NOT NULL"))
    if kw == "ROWS":
        if len(toks) != 4 or toks[2].text not in (">=", ">", "=", "<", "<=", "<>", "!=") \
                or toks[3].kind != "number":
            raise AsqlError("expected: EXPECT ROWS >= 1;", file, line)
        return Expect("rows", line, text, op=toks[2].text, number=toks[3].text)
    if kw == "COLUMNS" and len(toks) > 2 and toks[2].is_punct("("):
        if not toks[-1].is_punct(")"):
            raise AsqlError("expected: EXPECT COLUMNS (name TYPE, ...);", file, line)
        columns = []
        for part in split_commas(stmt[sig[2] + 1: sig[-1]]):
            if not part or part[0].kind not in ("ident", "qident"):
                raise AsqlError("expected: EXPECT COLUMNS (name TYPE, ...);", file, line)
            columns.append((part[0].text, source(strip(part[1:])).strip()))
        return Expect("columns", line, text, columns=columns)
    return Expect("row", line, text, body=strip(stmt[sig[0] + 1:]))


def _parse_persist(stmt: List[Token], file) -> Persist:
    stmt = strip(stmt)
    toks = [t for t in stmt if t.is_sig]
    line = toks[0].line
    bad = AsqlError("expected: PERSIST name [AFTER a AND b] [DAILY [AT 07:30]] [ON STALE FAIL | WARN | IGNORE];",
                    file, line)
    name = toks[1].text
    after: List[Tuple[str, ...]] = []
    every = at = on_stale = None
    j = 2
    n = len(toks)
    while j < n:
        kw = toks[j].kw
        if kw == "AFTER" and not after:
            while True:
                j += 1
                path = []
                while j < n and toks[j].kind == "ident" and toks[j].kw not in ("DAILY", "AT", "ON", "AND"):
                    path.append(toks[j].text)
                    j += 1
                    if j + 1 < n and toks[j].is_punct(".") and toks[j + 1].kind == "ident":
                        j += 1
                        continue
                    break
                if not path:
                    raise AsqlError("AFTER needs a name, e.g. PERSIST %s AFTER orders AND customers DAILY;" % name,
                                    file, line)
                after.append(tuple(path))
                if j < n and (toks[j].kw == "AND" or toks[j].is_punct(",")):
                    continue
                break
        elif kw == "DAILY" and every is None:
            every = "daily"
            j += 1
        elif kw == "AT" and at is None:
            j += 1
            if j >= n or toks[j].kind != "number" or not toks[j].text.isdigit():
                raise AsqlError("AT needs a time of day, e.g. AT 07:30 or AT 7", file, line)
            hour, minute = int(toks[j].text), 0
            j += 1
            if j + 1 < n and toks[j].is_punct(":") and toks[j + 1].kind == "number" and toks[j + 1].text.isdigit():
                minute = int(toks[j + 1].text)
                j += 2
            if j < n and toks[j].kw in ("AM", "PM"):
                if not 1 <= hour <= 12:
                    raise AsqlError("%d%s is not a time of day" % (hour, toks[j].text), file, line)
                hour = hour % 12 + (12 if toks[j].kw == "PM" else 0)
                j += 1
            if hour > 23 or minute > 59:
                raise AsqlError("%02d:%02d is not a time of day (use 00:00 to 23:59)" % (hour, minute),
                                file, line)
            at = hour * 60 + minute
        elif kw == "ON" and on_stale is None and j + 2 < n and toks[j + 1].kw == "STALE" \
                and toks[j + 2].kw in STALE_WORDS:
            on_stale = STALE_WORDS[toks[j + 2].kw]
            j += 3
        else:
            raise bad
    if at is not None and every is None:
        raise AsqlError("AT needs DAILY in front of it: PERSIST %s DAILY AT %02d:%02d;"
                        % ((name,) + divmod(at, 60)), file, line)
    if on_stale and every is None:
        raise AsqlError("ON STALE only means something with a schedule. Add DAILY, or remove it.", file, line)
    return Persist(name, name.lower(), after, every, at, on_stale, line, source(stmt))


def parse_statement(stmt: List[Token], file: Optional[str] = None):
    sig = [i for i, t in enumerate(stmt) if t.is_sig]
    first = stmt[sig[0]]
    second = stmt[sig[1]] if len(sig) > 1 else None
    kw = first.kw
    third = stmt[sig[2]] if len(sig) > 2 else None
    # No SQL query starts with one of these words, so a slip in the statement gets its own
    # message instead of being read as the final query.
    if kw == "PERSIST":
        if second is None or second.kind != "ident" or not (third is None or third.kw in PERSIST_CLAUSES):
            raise AsqlError("expected: PERSIST name [AFTER a AND b] [DAILY [AT 07:30]] "
                            "[ON STALE FAIL | WARN | IGNORE];  (name is a LET in this file)", file, first.line)
        return _parse_persist(stmt, file)
    if kw in ("USE", "IMPORT"):
        return _parse_use(stmt, file)
    if kw == "BUILD":
        return _parse_build(stmt, file)
    if kw == "EXPECT":
        return _parse_expect(stmt, file)
    if kw == "LET" and second is not None and second.kind == "ident":
        hint = AsqlError("expected: LET %s AS SELECT ...  or  LET %s(a, b) AS SELECT ..."
                         % (second.text, second.text), file, first.line)
        k = 2
        params = None
        if len(sig) > k and stmt[sig[k]].is_punct("("):
            close = next((j for j in range(k, len(sig)) if stmt[sig[j]].is_punct(")")), None)
            if close is None:
                raise hint
            if close == k + 1:
                raise AsqlError("LET %s() has no parameters. Write LET %s AS ... or name them: LET %s(a, b) AS ..."
                                % (second.text, second.text, second.text), file, first.line)
            params = _name_list([stmt[i] for i in sig[k:close + 1]], file, first.line, "LET " + second.text,
                                "parameter")
            if len({p.lower() for p in params}) != len(params):
                raise AsqlError("LET %s has the same parameter twice" % second.text, file, first.line)
            k = close + 1
        if len(sig) <= k or not (stmt[sig[k]].kw == "AS" or stmt[sig[k]].text == "="):
            raise hint
        body = unwrap_parens(stmt[sig[k] + 1:])
        if not body:
            raise AsqlError("LET %s has nothing after it" % second.text, file, first.line)
        return Decl("let", second.text, second.text.lower(), body, first.line, source(strip(stmt)),
                    params=params)
    if kw == "CONST" and second is not None and second.kind == "ident":
        depth = 0
        eq = None
        for j in range(2, len(sig)):
            t = stmt[sig[j]]
            if t.is_punct("("):
                depth += 1
            elif t.is_punct(")"):
                depth -= 1
            elif t.text == "=" and depth == 0:
                eq = j
                break
        if eq is None:
            raise AsqlError("expected: CONST %s = <value>  or  CONST %s INTEGER = <value>"
                            % (second.text, second.text), file, first.line)
        typ = source(strip(stmt[sig[1] + 1: sig[eq]])).strip() or None
        body = strip(stmt[sig[eq] + 1:])
        if not body:
            raise AsqlError("CONST %s has nothing after it" % second.text, file, first.line)
        return Decl("const", second.text, second.text.lower(), body, first.line, source(strip(stmt)),
                    type=typ)
    return Query(strip(stmt), first.line)


class ModuleSource:
    """One .asql file (or the interactive session): USEs, LET/CONSTs, a query."""

    def __init__(self, path, file: str):
        self.path: Tuple[str, ...] = tuple(path)
        self.key = self.path
        self.file = file
        self.namespace: Tuple[str, ...] = self.path[:-1]
        self.uses: List[Use] = []
        self.decls: List[Decl] = []
        self.query: Optional[List[Token]] = None
        self.query_line = 0
        self.build: Optional[Build] = None
        self.expects: List[Expect] = []
        self.persists: List[Persist] = []
        self.doc = ""

    def add(self, item) -> None:
        if isinstance(item, Use):
            self.uses.append(item)
        elif isinstance(item, Build):
            if self.build is not None:
                raise AsqlError("BUILD is already set on line %d" % self.build.line, self.file, item.line)
            self.build = item
        elif isinstance(item, Expect):
            self.expects.append(item)
        elif isinstance(item, Persist):
            d = self.final_binding(item.key)
            if d is None or d.kind != "let":
                lets = [x.name for x in self.current() if x.kind == "let" and x.params is None]
                raise AsqlError("PERSIST %s: there is no LET %s in this file%s" % (
                    item.name, item.name, " (it has: %s)" % ", ".join(lets) if lets else ""),
                    self.file, item.line)
            if d.params is not None:
                raise AsqlError("PERSIST %s: %s takes arguments, so it has no rows of its own to store"
                                % (item.name, d.name), self.file, item.line)
            if any(p.key == item.key for p in self.persists):
                raise AsqlError("%s is persisted twice" % item.name, self.file, item.line)
            self.persists.append(item)
        elif isinstance(item, Decl):
            prev = self.final_binding(item.key)
            if prev is not None and prev.kind != item.kind:
                raise AsqlError(
                    "'%s' is already a %s (line %d), so it can't also be a %s"
                    % (item.name, prev.kind.upper(), prev.line, item.kind.upper()),
                    self.file, item.line)
            item.version = prev.version + 1 if prev else 1
            item.index = len(self.decls)
            self.decls.append(item)
        else:
            self.query = item.tokens
            self.query_line = item.line

    def binding_before(self, key: str, index: int) -> Optional[Decl]:
        for d in reversed(self.decls[:index]):
            if d.key == key:
                return d
        return None

    def final_binding(self, key: str) -> Optional[Decl]:
        return self.binding_before(key, len(self.decls))

    def later_binding(self, key: str, index: int) -> Optional[Decl]:
        for d in self.decls[index + 1:]:
            if d.key == key:
                return d
        return None

    def current(self) -> List[Decl]:
        """The live binding of every name, in the order they were first set."""
        seen = {}
        for d in self.decls:
            seen[d.key] = d
        return list(seen.values())


def _leading_comment(tokens: List[Token]) -> str:
    lines = []
    for t in tokens:
        if t.kind == "comment":
            text = t.text
            if text.startswith("--"):
                lines.append(text[2:].strip())
            elif text.startswith("#"):  # BigQuery
                lines.append(text[1:].strip())
            else:
                lines.extend(l.strip(" *") for l in text[2:-2].strip().split("\n"))
        elif t.kind != "ws" or t.text.count("\n") > 1:
            break
    return " ".join(l for l in lines if l)


def parse_module(src: str, path, file: str, dialect: str = "") -> ModuleSource:
    module = ModuleSource(path, file)
    tokens = tokenize(src, file, dialect=dialect)
    module.doc = _leading_comment(tokens)
    for stmt in split_statements(tokens, file):
        item = parse_statement(stmt, file)
        if module.persists and not isinstance(item, Persist):
            raise AsqlError("PERSIST goes at the end of the file (the first one is on line %d). "
                            "Move this above it." % module.persists[0].line, file, item.line)
        if module.query is not None and not isinstance(item, (Expect, Persist)):
            raise AsqlError(
                "only EXPECT and PERSIST can follow the final query (it started on line %d). "
                "Put USE, LET, CONST and BUILD above it." % module.query_line, file, item.line)
        module.add(item)
    return module
