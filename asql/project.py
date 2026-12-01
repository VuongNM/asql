"""Project discovery, name resolution and compilation to plain SQL.

Everything that can be referenced is a *node*:

    ("m", module_key)                    the result of a model (a file)
    ("l", module_key, name, version)     a LET inside a model
    ("c", module_key, name, version)     a CONST inside a model
    ("f", module_key, name, version, args)   one call of a LET that takes arguments

Compiling a model walks the nodes it reaches, turns every LET and every
referenced model into a CTE, and pastes constants in as literals.
"""
from __future__ import annotations

import contextlib
import difflib
import hashlib
import os
import re
import textwrap
import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .lexer import AsqlError, Token, source, tokenize
from .parser import Decl, ModuleSource, Persist, parse_module, split_commas

Node = tuple

SEGMENT_RE = re.compile(r"^[^\W\d]\w*$")
SKIP_DIRS = {"build", "node_modules", "__pycache__", "venv"}

SESSION_KEY = ("$session",)
SCRATCH_KEY = ("$scratch",)
TEXT_TYPES = ("TEXT", "VARCHAR", "CHAR", "STRING", "DATE", "TIME", "TIMESTAMP", "DATETIME")
NOT_AN_ALIAS = {
    "WHERE", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "FULL", "CROSS", "NATURAL", "ON", "USING",
    "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "UNION", "INTERSECT", "EXCEPT", "WINDOW",
}

logging.getLogger("sqlglot").setLevel(logging.ERROR)


@dataclass
class Edit:
    start: int
    end: int
    kind: str  # "table" | "const" | "param"
    target: Optional[Node]
    alias: Optional[str]
    has_alias: bool
    line: int = 0
    text: str = ""  # for "param": the argument that replaces it


@dataclass
class Analysis:
    tokens: List[Token]
    edits: List[Edit]
    physical: Set[str]  # real tables it reads by a bare name
    ctes: Set[str] = field(default_factory=set)  # names its own WITHs define, at any depth
    top_ctes: Set[str] = field(default_factory=set)  # those of the WITH the query starts with


@dataclass
class Compiled:
    sql: str
    externals: List[Node]
    order: List[Node]
    names: Dict[Node, str] = field(default_factory=dict)


MAX_NAME = 63  # Postgres cuts longer names off silently, so we shorten them ourselves

# Words no database lets you use bare as a table alias. A file or LET with one of
# these names gets its generated name quoted.
RESERVED = frozenset("""
    ALL ALTER AND ANY AS ASC BETWEEN BY CASE CAST CHECK COLLATE COLUMN CONSTRAINT CREATE CROSS
    CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP DEFAULT DELETE DESC DISTINCT DROP ELSE END EXCEPT
    EXISTS FALSE FETCH FOR FOREIGN FROM FULL GRANT GROUP HAVING IN INNER INSERT INTERSECT INTO IS
    JOIN LEFT LIKE LIMIT NATURAL NOT NULL OFFSET ON OR ORDER OUTER PRIMARY REFERENCES RIGHT SELECT
    SET TABLE THEN TO TRUE UNION UNIQUE UPDATE USING VALUES WHEN WHERE WINDOW WITH
""".split())
# Extra ones on databases that keep the case of an unquoted name (so only quote what must be).
RESERVED_BY_DIALECT = {
    "postgres": frozenset("""
        ANALYSE ANALYZE ARRAY ASYMMETRIC AUTHORIZATION BINARY BOTH COLLATION CONCURRENTLY
        CURRENT_CATALOG CURRENT_ROLE CURRENT_SCHEMA CURRENT_USER DEFERRABLE DO FREEZE ILIKE INITIALLY
        ISNULL LATERAL LEADING LOCALTIME LOCALTIMESTAMP NOTNULL ONLY OVERLAPS PLACING RETURNING
        SESSION_USER SIMILAR SOME SYMMETRIC TABLESAMPLE TRAILING USER VARIADIC VERBOSE
    """.split()),
    "sqlite": frozenset("""
        ADD AUTOINCREMENT COMMIT DEFERRABLE ESCAPE GLOB INDEX INDEXED ISNULL MATCH NOTHING NOTNULL
        REGEXP RETURNING TRANSACTION TRIGGER VIEW
    """.split()),
    "duckdb": frozenset("""
        ANALYSE ANALYZE ARRAY ASYMMETRIC BOTH DEFERRABLE DO INITIALLY LATERAL LEADING ONLY PIVOT
        PLACING QUALIFY RETURNING SOME SYMMETRIC TRAILING UNPIVOT VARIADIC
    """.split()),
    "bigquery": frozenset("""
        ARRAY ASSERT_ROWS_MODIFY AT CONTAINS CUBE CURRENT DEFINE ENUM ESCAPE EXCLUDE EXTRACT FOLLOWING
        GROUPING GROUPS HASH IF IGNORE INTERVAL LATERAL LOOKUP MERGE NEW NO NULLS OF OVER PARTITION
        PRECEDING PROTO QUALIFY RANGE RECURSIVE RESPECT ROLLUP ROWS SOME STRUCT TABLESAMPLE TREAT
        UNBOUNDED UNNEST WITHIN
    """.split()),
}


def safe_name(name: str, dialect: str = "") -> str:
    """A generated step name or alias, quoted only when it is a reserved word."""
    word = name.upper()
    if word in RESERVED or word in RESERVED_BY_DIALECT.get(dialect, ()):
        return quote_name(name, dialect)
    return name


def _with_of(node):
    """The WITH clause attached to a query, whatever this sqlglot version calls it."""
    args = getattr(node, "args", {})
    w = args.get("with_") or args.get("with")
    return w if isinstance(w, exp.With) else None


def cte_names(tree) -> Set[str]:
    return {c.alias.lower() for c in tree.find_all(exp.CTE)}


def bound_to_cte(table) -> bool:
    """True when this table name is a CTE that is in scope where the name is written.

    A CTE is visible in the query it belongs to and in the CTEs that follow it
    (and in itself when the WITH is recursive). It is not visible anywhere else.
    """
    name = table.name.lower()
    node, inside = table, None  # inside: the CTE whose body we are climbing out of
    while node.parent is not None:
        parent = node.parent
        if isinstance(node, exp.CTE):
            inside = node
        elif isinstance(node, exp.With):
            ctes = list(node.expressions)
            at = next((i for i, c in enumerate(ctes) if c is inside), len(ctes))
            visible = ctes if node.args.get("recursive") else ctes[:at]
            if any(c.alias.lower() == name for c in visible):
                return True
            inside = None
        else:
            w = _with_of(parent)
            if w is not None and any(c.alias.lower() == name for c in w.expressions):
                return True
        node = parent
    return False


def _protected_lines(text: str, dialect: str) -> Set[int]:
    """Line numbers (from 0) that start inside a text value or a quoted name: never re-indent those."""
    out: Set[int] = set()
    line = 0
    try:
        tokens = tokenize(text, dialect=dialect)
    except AsqlError:
        return set(range(text.count("\n") + 1))  # can't tell: touch nothing
    for t in tokens:
        n = t.text.count("\n")
        if n and t.kind in ("string", "qident"):
            out.update(range(line + 1, line + n + 1))
        line += n
    return out


@dataclass(frozen=True)
class Rel:
    """Where a model is stored. schema "" means the database's default schema (dataset on BigQuery)."""
    schema: str
    table: str
    engine: str = ""  # the database it lives in, which decides how the name is quoted

    def ref(self, dialect: str) -> str:
        """The name as it is written inside SQL of the given dialect."""
        return (quote_name(self.schema, dialect) + "." if self.schema else "") + quote_name(self.table, dialect)

    @property
    def sql(self) -> str:
        """The name in a statement sent straight to the database."""
        return self.ref(self.engine)

    @property
    def label(self) -> str:
        return (self.schema + "." if self.schema else "") + self.table

    def plus(self, suffix: str) -> "Rel":
        return Rel(self.schema, self.table + suffix, self.engine)


@dataclass
class Target:
    """Something batch mode stores as a table: a file's result or a PERSISTed variable."""
    node: Node
    module: ModuleSource
    path: tuple  # the file's path, plus the variable's name for a PERSIST
    persist: Optional[Persist] = None

    @property
    def label(self) -> str:
        return ".".join(self.path)


@dataclass
class Step:
    module: ModuleSource
    name: str  # table name, quoted, ready to paste into SQL
    sql: str
    deps: List[str]  # labels of the tables it reads or must come after
    rel: Rel = Rel("", "")
    target: Optional[Target] = None
    after: List[str] = field(default_factory=list)  # the AFTER part of deps
    for_checks: List[str] = field(default_factory=list)  # the part of deps only its EXPECT lines read

    @property
    def label(self) -> str:
        return self.target.label if self.target else ".".join(self.module.path)

    @property
    def persist(self) -> Optional[Persist]:
        return self.target.persist if self.target else None

    @property
    def build(self):
        """BUILD and EXPECT describe the file's own table, not its persisted variables."""
        return None if self.persist else self.module.build

    @property
    def expects(self) -> list:
        return [] if self.persist else self.module.expects


def _wrap(value: str, dialect: str = "") -> str:
    return value if _is_atomic(value, dialect) else "(" + value + ")"


def _is_atomic(text: str, dialect: str = "") -> bool:
    """True when a constant's value can be pasted without extra parentheses."""
    sig = [t for t in tokenize(text, dialect=dialect) if t.is_sig]
    if len(sig) <= 1:
        return True
    if not sig[0].is_punct("("):
        return False
    depth = 0
    for i, t in enumerate(sig):
        if t.is_punct("("):
            depth += 1
        elif t.is_punct(")"):
            depth -= 1
            if depth == 0:
                return i == len(sig) - 1
    return False


def _tidy(body: str, dialect: str = "") -> str:
    """Remove the indentation the statement had in its file, without touching multi-line text values."""
    body = body.strip()
    lines = body.split("\n")
    if len(lines) == 1:
        return body
    keep = _protected_lines(body, dialect)
    free = [l for i, l in enumerate(lines) if i and i not in keep and l.strip()]
    cut = min((len(l) - len(l.lstrip()) for l in free), default=0)
    return "\n".join(l if i == 0 or i in keep else l[cut:] if l.strip() else ""
                     for i, l in enumerate(lines))


def _indent(body: str, by: str, dialect: str = "") -> str:
    keep = _protected_lines(body, dialect)
    return "\n".join(l if i in keep or not l.strip() else by + l for i, l in enumerate(body.split("\n")))


def quote_name(name: str, dialect: str = "") -> str:
    if dialect == "bigquery":  # there, "double quotes" make a text value
        return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"
    return '"' + name.replace('"', '""') + '"'


class Project:
    def __init__(self, root: str, dialect: str = "sqlite"):
        self.root = os.path.realpath(root)  # realpath: /tmp and /private/tmp are one folder
        self.dialect = dialect
        self.modules: Dict[tuple, ModuleSource] = {}
        self.overrides: Dict[str, str] = {}
        self._cache: Dict[Node, Analysis] = {}
        self._by_module: Dict[tuple, Set[Node]] = {}
        self._targets: Optional[Dict[Node, Target]] = None
        self.reload()

    # ------------------------------------------------------------ discovery

    def reload(self) -> None:
        keep = {k: m for k, m in self.modules.items() if k[0].startswith("$")}
        old = self.modules
        self.modules = {}
        try:
            self._load()
        except AsqlError:
            self.modules = old  # a broken file must not take the session's variables with it
            raise
        self.modules.update(keep)
        self._cache = {}
        self._targets = None

    def _load(self) -> None:
        for dirpath, dirnames, filenames in os.walk(self.root):
            top = os.path.abspath(dirpath) == self.root  # `build` is a fine namespace name further down
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")
                                 and not (top and d in SKIP_DIRS) and d != "__pycache__")
            for fname in sorted(filenames):
                if not fname.endswith(".asql"):
                    continue
                full = os.path.join(dirpath, fname)
                rel = os.path.relpath(full, self.root)
                parts = rel[: -len(".asql")].split(os.sep)
                path = tuple(seg for part in parts for seg in part.split("."))
                for seg in path:
                    if not SEGMENT_RE.match(seg):
                        raise AsqlError(
                            "'%s' is not a usable name. Use letters, digits and _ "
                            "between the dots or folders." % seg, rel)
                if path in self.modules:
                    raise AsqlError(
                        "%s is defined twice: %s and %s"
                        % (".".join(path), self.modules[path].file, rel))
                try:
                    with open(full, encoding="utf-8-sig") as fh:  # -sig: a BOM from Windows editors is fine
                        text = fh.read()
                except UnicodeDecodeError:
                    raise AsqlError("this file is not UTF-8 text. Save it as UTF-8.", rel)
                self.modules[path] = parse_module(text, path, rel, self.dialect)

    def models(self) -> List[ModuleSource]:
        return [m for k, m in sorted(self.modules.items()) if not k[0].startswith("$")]

    def find(self, name: str) -> ModuleSource:
        """A model by dotted path or by file path."""
        if name.endswith(".asql") or os.sep in name:
            rel = os.path.relpath(os.path.realpath(name), self.root)
            for m in self.models():
                if m.file == rel:
                    return m
            raise AsqlError("%s is not an .asql file under %s" % (name, self.root))
        key = tuple(name.split("."))
        if key in self.modules:
            return self.modules[key]
        owner = self.modules.get(key[:-1]) if len(key) > 1 else None
        inner = owner.final_binding(key[-1].lower()) if owner is not None else None
        if inner is not None:
            raise AsqlError("%s is a %s inside %s, and this command takes a file. To see it, run `asql shell` "
                            "and type:  %s;" % (name, "CONST" if inner.kind == "const" else "LET",
                                                 ".".join(key[:-1]), name))
        raise AsqlError("there is no model named %s%s" % (name, self._did_you_mean([name])))

    def set_constant(self, name: str, value: str) -> None:
        """Override a constant for this run. `name` is NAME or a.b.File.NAME."""
        known: Dict[str, str] = {}  # lower-case -> as written, for the suggestion
        for m in self.models():
            for d in m.decls:
                if d.kind == "const":
                    known.setdefault(d.key, d.name)
                    full = ".".join(m.path + (d.name,))
                    known[full.lower()] = full
        if name.lower() not in known:
            close = difflib.get_close_matches(name.lower(), sorted(known), n=1, cutoff=0.6)
            raise AsqlError("--set %s: there is no constant named %s%s" % (
                name, name, ". Did you mean %s?" % known[close[0]] if close else ""))
        if not value.strip():
            raise AsqlError("--set %s needs a value, like --set %s=10" % (name, name))
        self.overrides[name.lower()] = value
        self._cache = {}

    # --------------------------------------------------------------- naming

    def display(self, nid: Node) -> str:
        m = self.modules[nid[1]]
        head = "" if m.key[0].startswith("$") else ".".join(m.path)
        if nid[0] == "m":
            return head or "(this session)"
        d = self.decl(nid)
        args = "(%s)" % ", ".join(nid[4]) if nid[0] == "f" else ""
        return (head + "." if head else "") + d.name + args

    def decl(self, nid: Node) -> Decl:
        for d in self.modules[nid[1]].decls:
            if d.key == nid[2] and d.version == nid[3]:
                return d
        raise KeyError(nid)

    @staticmethod
    def node_of(module: ModuleSource, d: Decl) -> Node:
        return ("l" if d.kind == "let" else "c", module.key, d.key, d.version)

    def has_result(self, m: ModuleSource) -> bool:
        return m.query is not None or any(d.kind == "let" and d.params is None for d in m.decls)

    def builds_result(self, m: ModuleSource) -> bool:
        """A file that persists variables only gets a table of its own if it ends in a query."""
        return m.query is not None or (not m.persists and self.has_result(m))

    def targets(self) -> Dict[Node, Target]:
        """Everything batch mode writes as a table."""
        if self._targets is None:
            found: Dict[Node, Target] = {}
            for m in self.models():
                for p in m.persists:
                    d = m.final_binding(p.key)
                    found[self.node_of(m, d)] = Target(self.node_of(m, d), m, m.path + (d.name,), p)
                if self.builds_result(m):
                    found[("m", m.key)] = Target(("m", m.key), m, m.path)
            self._targets = found
        return self._targets

    def find_targets(self, name: str) -> List[Target]:
        """Tables by name: a persisted variable (a.b.File.variable), or everything a file writes."""
        all_t = self.targets()
        for t in all_t.values():
            if t.persist is not None and t.label == name:
                return [t]
        m = self.find(name)
        mine = [t for t in all_t.values() if t.module is m]
        if not mine:
            raise AsqlError("%s has no query, only constants" % ".".join(m.path), m.file)
        return mine

    def after_nodes(self, t: Target) -> List[Node]:
        """The tables named in a PERSIST's AFTER."""
        nodes: List[Node] = []
        if t.persist is None:
            return nodes
        m, all_t = t.module, self.targets()
        for segs in t.persist.after:
            name = ".".join(segs)
            nid = self.resolve(m, len(m.decls), segs, {"m", "l"}, t.persist.line)
            if nid is None:
                raise AsqlError("AFTER %s: there is no model or variable named %s%s" % (
                    name, name, self._did_you_mean([name, ".".join(m.namespace + segs)])),
                    m.file, t.persist.line)
            if nid == t.node:
                raise AsqlError("%s can't come after itself" % t.persist.name, m.file, t.persist.line)
            if nid not in all_t:
                hint = "Add PERSIST %s; so it has one" % self.decl(nid).name if nid[0] == "l" and \
                    nid[1] == m.key else "AFTER can only wait for a table that ASQL writes"
                raise AsqlError("AFTER %s: %s is not written as a table, so there is nothing to wait for. %s."
                                % (name, self.display(nid), hint), m.file, t.persist.line)
            if nid not in nodes:
                nodes.append(nid)
        return nodes

    @contextlib.contextmanager
    def scratch(self, module: ModuleSource, text: str, line: int = 1):
        """A throwaway model that sees what `module` sees and has `text` as its query."""
        s = ModuleSource(SCRATCH_KEY, module.file)
        s.namespace = module.namespace
        s.uses = module.uses
        s.decls = module.decls
        s.query = tokenize(text, module.file, line, self.dialect)
        s.query_line = line
        self._forget_module(SCRATCH_KEY)
        self.modules[SCRATCH_KEY] = s
        try:
            yield s
        finally:
            self.modules.pop(SCRATCH_KEY, None)
            self._forget_module(SCRATCH_KEY)

    def _forget_module(self, key: tuple) -> None:
        for nid in self._by_module.pop(key, ()):
            self._cache.pop(nid, None)

    def _did_you_mean(self, attempts: List[str]) -> str:
        known: List[str] = []
        for m in self.models():
            dotted = ".".join(m.path)
            known.append(dotted)
            known.extend(dotted + "." + d.name for d in m.current())
        lowered = {k.lower(): k for k in known}
        for attempt in attempts:
            hit = difflib.get_close_matches(attempt.lower(), list(lowered), n=1, cutoff=0.6)
            if hit:
                return ". Did you mean %s?" % lowered[hit[0]]
        return ""

    # ----------------------------------------------------------- resolution

    def lookup(self, key: tuple) -> Optional[Node]:
        m = self.modules.get(key)
        if m is not None:
            return ("m", key)
        if len(key) > 1:
            m = self.modules.get(key[:-1])
            if m is not None:
                d = m.final_binding(key[-1].lower())
                if d is not None:
                    return self.node_of(m, d)
        return None

    def resolve(self, module: ModuleSource, index: int, segs: tuple, want: Set[str],
                line: Optional[int] = None) -> Optional[Node]:
        """What a dotted name means inside `module`, seen from statement `index`.

        Order: a LET/CONST set earlier in the same file, then USE, then a
        neighbour in the same namespace, then the full path from the root.
        """
        if len(segs) == 1:
            d = module.binding_before(segs[0].lower(), index)
            if d is not None:
                nid = self.node_of(module, d)
                return nid if nid[0] in want else None
        me = ("m", module.key)
        found: List[Node] = []
        for u in module.uses:
            if u.star:
                key = u.path + segs
            elif segs[0] == u.alias:
                key = u.path + segs[1:]
            else:
                continue
            r = self.lookup(key)
            if r is not None and r != me and r[0] in want and r not in found:
                found.append(r)
        if len(found) > 1:
            raise AsqlError(
                "'%s' could be %s. Write the full path."
                % (".".join(segs), " or ".join(self.display(r) for r in found)),
                module.file, line)
        if found:
            return found[0]
        for key in (module.namespace + segs, segs):
            r = self.lookup(key)
            if r is not None and r != me and r[0] in want:
                return r
        return None

    def _explain_unknown(self, module: ModuleSource, index: int, segs: tuple, line: int) -> None:
        """Raise when an unresolved table name is clearly a mistake, not a real table."""
        if len(segs) == 1:
            later = module.later_binding(segs[0].lower(), index)
            if later is not None and module.binding_before(segs[0].lower(), index + 1) is None:
                raise AsqlError(
                    "'%s' is used before it is set (%s %s is on line %d)"
                    % (segs[0], later.kind.upper(), later.name, later.line),
                    module.file, line)
            return
        tops = {k[0] for k in self.modules if not k[0].startswith("$")}
        aliases = {u.alias for u in module.uses if u.alias}
        neighbour = (module.namespace + segs[:1]) in self.modules
        if segs[0] in tops or segs[0] in aliases or neighbour:
            name = ".".join(segs)
            attempts = [name, ".".join(module.namespace + segs)]
            for u in module.uses:
                if u.alias == segs[0]:
                    attempts.append(".".join(u.path + segs[1:]))
            raise AsqlError("there is no model or variable named %s%s"
                            % (name, self._did_you_mean(attempts)), module.file, line)

    # ------------------------------------------------------------- analysis

    def _body(self, nid: Node) -> Tuple[List[Token], int]:
        m = self.modules[nid[1]]
        if nid[0] == "m":
            if m.query is not None:
                return m.query, len(m.decls)
            lets = [d for d in m.decls if d.kind == "let" and d.params is None]
            if not lets:
                raise AsqlError("%s has no query to run%s" % (
                    self.display(nid), " (only constants)" if any(d.kind == "const" for d in m.decls) else ""),
                    m.file)
            return tokenize("SELECT * FROM " + lets[-1].name, m.file, lets[-1].line, self.dialect), len(m.decls)
        d = self.decl(nid)
        if nid[0] == "c":
            dotted = ".".join(m.path + (d.name,)).lower()
            for name in (dotted, d.key):
                if name in self.overrides:
                    value = self.overrides[name].strip()
                    was = [t for t in d.body if t.is_sig]
                    textish = d.type.upper().startswith(TEXT_TYPES) if d.type is not None \
                        else len(was) == 1 and was[0].kind == "string"  # it holds text now, so it still does
                    if textish and value[:1] not in ("'", '"', "(") and value.upper() != "NULL":
                        value = "'" + value.replace("'", "''") + "'"
                    return tokenize(value, m.file, d.line, self.dialect), d.index
        return d.body, d.index

    def parse(self, text: str, file: Optional[str], line: int, wrap: bool = False):
        """Parse SQL with the real parser. `wrap` reads a bare expression."""
        try:
            tree = sqlglot.parse_one(("SELECT " if wrap else "") + text, dialect=self.dialect)
        except SqlglotError as e:
            errors = getattr(e, "errors", None) or [{}]
            err = errors[0]
            near = err.get("highlight")
            detail = err.get("description") or str(e)
            if "<class" in detail:
                detail = ""
            detail = re.sub(r"<Token token_type: [^>]*?text: SENTINEL, [^>]*>", "the end of the statement", detail)
            # the parser prints its own token objects; show the word instead
            detail = re.sub(r"<Token token_type: [^>]*?text: (.*?), line: [^>]*>", r"'\1'", detail)
            msg = "the SQL can't be read" + (" near '%s'" % near if near else "")
            raise AsqlError(msg + (": " + detail if detail else ""), file,
                            line + (err.get("line") or 1) - 1)
        if not wrap and not isinstance(tree, (exp.Query, exp.Values)):
            raise AsqlError("expected a query (SELECT ...), found %s" % tree.key.upper(), file, line)
        return tree

    def analyze(self, nid: Node) -> Analysis:
        cached = self._cache.get(nid)
        if cached is not None:
            return cached
        module = self.modules[nid[1]]
        tokens, index = self._body(nid)
        wrap = nid[0] == "c"
        shift = len("SELECT ") if wrap else 0
        tree = self.parse(source(tokens), module.file, tokens[0].line, wrap)

        start_at: Dict[int, int] = {}
        end_at: Dict[int, int] = {}
        pos = 0
        for i, t in enumerate(tokens):
            start_at[pos] = i
            end_at[pos + len(t.text) - 1] = i
            pos += len(t.text)

        def span(parts):
            """Token range of a dotted name, or None if it can't be rewritten."""
            for p in parts:
                if not isinstance(p, exp.Identifier) or "start" not in p.meta or p.args.get("quoted"):
                    return None
            a = start_at.get(parts[0].meta["start"] - shift)
            b = end_at.get(parts[-1].meta["end"] - shift)
            return None if a is None or b is None else (a, b + 1)

        edits: List[Edit] = []
        physical: Set[str] = set()
        own_ctes = cte_names(tree)
        params: Dict[str, str] = {}
        if nid[0] == "f":
            params = {p.lower(): a for p, a in zip(self.decl(nid).params, nid[4])}
        elif nid[0] == "l" and self.decl(nid).params is not None:
            params = {p.lower(): p for p in self.decl(nid).params}  # the definition itself, not a call

        for table in tree.find_all(exp.Table):
            parts = list(table.parts)
            where = span(parts) if parts else None
            if where is None:
                # A quoted name always means the real table, so no step may take that name.
                if len(parts) == 1 and isinstance(parts[0], exp.Identifier):
                    physical.add(parts[0].name.lower())
                continue
            segs = tuple(p.name for p in parts)
            line = tokens[where[0]].line
            if len(segs) == 1 and bound_to_cte(table):
                continue
            if len(segs) == 1 and segs[0].lower() in params:
                raise AsqlError("%s is an argument of %s, and an argument can't stand for a table. "
                                "Arguments are values." % (segs[0], self.decl(nid).name), module.file, line)
            target = self.resolve(module, index, segs, {"m", "l", "c"}, line)
            if target is None:
                self._explain_unknown(module, index, segs, line)
                if len(segs) == 1:
                    physical.add(segs[0].lower())
                continue
            if target[0] == "c":
                raise AsqlError("%s is a constant, not a table" % ".".join(segs), module.file, line)
            if target[0] == "m" and not self.has_result(self.modules[target[1]]):
                raise AsqlError("%s has no query, only constants" % ".".join(segs), module.file, line)
            if target[0] == "l" and self.decl(target).params is not None:
                d = self.decl(target)
                raise AsqlError("%s needs arguments: %s(%s)" % (".".join(segs), d.name, ", ".join(d.params)),
                                module.file, line)
            edits.append(Edit(where[0], where[1], "table", target, segs[-1], bool(table.alias), line))

        for column in tree.find_all(exp.Column):
            if isinstance(column.this, exp.Star):
                continue
            parts = list(column.parts)
            top = column
            while (isinstance(top.parent, exp.Dot) and top.parent.this is top
                   and isinstance(top.parent.expression, exp.Identifier)):
                top = top.parent
                parts.append(top.expression)
            where = span(parts)
            if where is None:
                continue
            segs = tuple(p.name for p in parts)
            line = tokens[where[0]].line
            if len(segs) == 1 and segs[0].lower() in params:
                edits.append(Edit(where[0], where[1], "param", None, None, True, line, params[segs[0].lower()]))
                continue
            target = self.resolve(module, index, segs, {"c"}, line)
            if target is not None:
                edits.append(Edit(where[0], where[1], "const", target, None, True, line))
                continue
            if len(segs) == 1:
                # CONST A = B + 1; CONST B = 2;  B is not set yet where A needs it.
                later = module.later_binding(segs[0].lower(), index) if nid[0] == "c" else None
                if later is not None and later.kind == "const":
                    raise AsqlError("'%s' is used before it is set (CONST %s is on line %d)"
                                    % (segs[0], later.name, later.line), module.file, line)
            elif len(segs) > 2:
                # a.b.Model.column: the table is known here by its last name (Model), so say that.
                owner = self.resolve(module, index, segs[:-1], {"m", "l"}, line)
                prefix = span(parts[:-1])
                if owner is not None and prefix is not None:
                    edits.append(Edit(prefix[0], prefix[1], "param", None, None, True, line,
                                      safe_name(segs[-2], self.dialect)))

        edits = self._calls(nid, module, index, tokens, edits)
        top = _with_of(tree)
        result = Analysis(tokens, edits, physical, own_ctes,
                          {c.alias.lower() for c in top.expressions} if top is not None else set())
        self._cache[nid] = result
        if nid[1][0].startswith("$"):  # throwaway modules are forgotten as a group
            self._by_module.setdefault(nid[1], set()).add(nid)
        return result

    def const_text(self, nid: Node, file: Optional[str] = None, line: Optional[int] = None,
                   _path: tuple = ()) -> str:
        """A constant's value as plain SQL text."""
        if nid in _path:
            loop = _path[_path.index(nid):] + (nid,)
            raise AsqlError("circular reference: " + " -> ".join(self.display(x) for x in loop), file, line)
        a = self.analyze(nid)
        pieces = [t.text for t in a.tokens]
        for e in sorted(a.edits, key=lambda e: e.start, reverse=True):
            if e.kind == "param":
                pieces[e.start:e.end] = [e.text]
                continue
            if e.kind != "const":
                raise AsqlError("%s reads a table, so it can't be passed as an argument"
                                % self.display(nid), file, line)
            pieces[e.start:e.end] = [_wrap(self.const_text(e.target, file, line, _path + (nid,)), self.dialect)]
        return "".join(pieces).strip()

    def _calls(self, nid: Node, module: ModuleSource, index: int, tokens: List[Token],
               edits: List[Edit]) -> List[Edit]:
        """Find `name(args)` where name is a LET that takes arguments."""
        n = len(tokens)
        i = 0
        while i < n:
            t = tokens[i]
            if t.kind != "ident" or (i > 0 and tokens[i - 1].is_punct(".")):
                i += 1
                continue
            end = i + 1
            while end + 1 < n and tokens[end].is_punct(".") and tokens[end + 1].kind == "ident":
                end += 2
            j = end
            while j < n and not tokens[j].is_sig:
                j += 1
            segs = tuple(tokens[k].text for k in range(i, end, 2))
            target = None
            if j < n and tokens[j].is_punct("("):
                target = self.resolve(module, index, segs, {"l"}, t.line)
            if target is None or self.decl(target).params is None:
                i = end
                continue
            d = self.decl(target)
            before = next((tokens[k] for k in range(i - 1, -1, -1) if tokens[k].is_sig), None)
            if before is None or not (before.kw in ("FROM", "JOIN") or before.is_punct(",")):
                raise AsqlError("%s(...) gives a table, so it can only be used where a table can: "
                                "after FROM or JOIN" % d.name, module.file, t.line)
            depth, close = 0, j
            for k in range(j, n):
                if tokens[k].is_punct("("):
                    depth += 1
                elif tokens[k].is_punct(")"):
                    depth -= 1
                    if depth == 0:
                        close = k
                        break
            args: List[str] = []
            pos = j + 1
            for part in split_commas(tokens[j + 1:close]) if any(x.is_sig for x in tokens[j + 1:close]) else []:
                if not part:
                    raise AsqlError("%s(...) has an empty argument. Check the commas." % d.name,
                                    module.file, t.line)
                while pos < close and tokens[pos] is not part[0]:
                    pos += 1
                a, b = pos, pos + len(part)
                pieces = [x.text for x in part]
                for e in sorted((e for e in edits if a <= e.start and e.end <= b),
                                key=lambda e: e.start, reverse=True):
                    if e.kind == "table":
                        raise AsqlError("an argument of %s can't be a table" % d.name, module.file, t.line)
                    value = e.text if e.kind == "param" else self.const_text(e.target, module.file, t.line)
                    pieces[e.start - a:e.end - a] = [_wrap(value, self.dialect)]
                args.append("".join(pieces).strip())
                pos = b
            if len(args) != len(d.params):
                raise AsqlError("%s takes %d argument%s (%s), but got %d" % (
                    d.name, len(d.params), "" if len(d.params) == 1 else "s", ", ".join(d.params),
                    len(args)), module.file, t.line)
            edits = [e for e in edits if not (i <= e.start and e.end <= close + 1)]
            nxt = next((x for x in tokens[close + 1:] if x.is_sig), None)
            has_alias = nxt is not None and (nxt.kind == "qident" or (
                nxt.kind == "ident" and nxt.kw not in NOT_AN_ALIAS))
            call: Node = ("f", target[1], target[2], target[3], tuple(args))
            edits.append(Edit(i, close + 1, "table", call, segs[-1], has_alias, t.line))
            i = close + 1
        return edits

    def forget(self, nid: Node) -> None:
        self._cache.pop(nid, None)

    def dependencies(self, nid: Node) -> List[Node]:
        seen: List[Node] = []
        for e in self.analyze(nid).edits:
            if e.target is not None and e.target not in seen:
                seen.append(e.target)
        return seen

    def walk(self, roots: List[Node], outside=None) -> Tuple[List[Node], List[Node]]:
        """Every node reachable from `roots`, inputs first. Raises on a circular reference.

        `outside(node)` marks nodes that are read from a table instead of being inlined;
        they are returned separately and not walked into. No recursion: chains can be long.
        """
        order: List[Node] = []
        externals: List[Node] = []
        seen_outside: Set[Node] = set()
        state: Dict[Node, int] = {}
        for start in roots:
            if start in state:
                continue
            state[start] = 0
            path = [start]
            stack = [iter(self.dependencies(start))]
            while stack:
                nid = path[-1]
                pushed = False
                for dep in stack[-1]:
                    if outside is not None and outside(dep):
                        if dep not in seen_outside:
                            seen_outside.add(dep)
                            externals.append(dep)
                        continue
                    st = state.get(dep)
                    if st == 1:
                        continue
                    if st == 0:
                        loop = path[path.index(dep):] + [dep]
                        raise AsqlError("circular reference: " + " -> ".join(self.display(x) for x in loop),
                                        self.modules[dep[1]].file)
                    if dep[0] == "f" and any(p[0] in ("f", "l") and p[1:4] == dep[1:4] for p in path):
                        d = self.decl(dep)  # every call has new arguments, so it would never end
                        raise AsqlError("%s calls itself, directly or through another LET. "
                                        "A LET can't be recursive." % d.name, self.modules[dep[1]].file, d.line)
                    state[dep] = 0
                    path.append(dep)
                    stack.append(iter(self.dependencies(dep)))
                    pushed = True
                    break
                if not pushed:
                    stack.pop()
                    path.pop()
                    state[nid] = 1
                    order.append(nid)
        return order, externals

    def roots(self, m: ModuleSource) -> List[Node]:
        nodes = [self.node_of(m, d) for d in m.decls]
        if self.has_result(m):
            nodes.append(("m", m.key))
        return nodes

    # ---------------------------------------------------------- compilation

    def compile(self, module: ModuleSource,
                external: Optional[Callable[[Target], str]] = None,
                root: Optional[Node] = None) -> Compiled:
        """One standalone SQL query for `module` (or for `root`, one of its variables).

        With `external`, other tables are not inlined: they are read from the
        table that `external(target)` names (this is what batch mode does).
        """
        root = root or ("m", module.key)
        stored = self.targets() if external is not None else {}
        outside = (lambda dep: dep != root and dep in stored) if external is not None else None
        order, externals = self.walk([root], outside)

        used: Set[str] = set()
        for nid in order:
            a = self.analyze(nid)
            used |= a.physical | a.ctes  # no step may take the name of a real table or of a CTE
        # The final query's WITH is merged with the steps, so one of its names would hide a
        # real table of the same name from every step.
        mine = self.analyze(root)
        for nid in order:
            clash = mine.top_ctes & self.analyze(nid).physical if nid != root else set()
            if clash:
                name = sorted(clash)[0]
                raise AsqlError("the WITH here names a step %s, but %s reads the real table %s. "
                                "Give the step another name." % (name, self.display(nid), name),
                                self.modules[root[1]].file, mine.tokens[0].line)
        names: Dict[Node, str] = {}
        for nid in externals:
            names[nid] = external(stored[nid])
        for nid in order:
            if nid == root or nid[0] == "c":
                continue
            m = self.modules[nid[1]]
            mangled = "__".join(m.path).replace("$", "")
            if nid[0] == "m":
                options = [mangled]
            else:
                d = self.decl(nid)
                local = d.name + ("" if d.version == 1 else "__%d" % d.version)
                if nid[0] == "f":
                    local += "__" + hashlib.sha1(repr(nid[4]).encode()).hexdigest()[:6]
                options = [mangled + "__" + local]
                if m.key == module.key:
                    options.insert(0, local)
            options = [o if len(o.encode()) <= MAX_NAME else  # the limit is in bytes, and đ takes two
                       o.encode()[:MAX_NAME - 9].decode("utf-8", "ignore") + "_"
                       + hashlib.sha1(o.encode()).hexdigest()[:8] for o in options]
            name = next((o for o in options if o.lower() not in used), None)
            k = 2
            while name is None:
                trial = "%s__%d" % (options[-1], k)
                name = trial if trial.lower() not in used else None
                k += 1
            used.add(name.lower())
            names[nid] = name

        def render(nid: Node) -> str:
            a = self.analyze(nid)
            pieces = [t.text for t in a.tokens]
            for e in sorted(a.edits, key=lambda e: e.start, reverse=True):
                if e.kind == "table":
                    text = names[e.target]
                    if e.target not in externals:
                        text = safe_name(text, self.dialect)
                    if not e.has_alias and text.lower() != e.alias.lower():
                        text += " AS " + safe_name(e.alias, self.dialect)
                elif e.kind == "param":
                    text = _wrap(e.text, self.dialect)
                else:
                    text = _wrap(render(e.target).strip(), self.dialect)
                pieces[e.start:e.end] = [text]
            return "".join(pieces).strip()

        ctes = [(safe_name(names[nid], self.dialect), _tidy(render(nid), self.dialect))
                for nid in order if nid != root and nid[0] != "c"]
        main = _tidy(render(root), self.dialect)
        if not ctes:
            return Compiled(main, externals, order, names)

        head = "WITH"
        tail = "\n" + main
        main_tokens = tokenize(main, dialect=self.dialect)
        sig = [i for i, t in enumerate(main_tokens) if t.is_sig]
        if sig and main_tokens[sig[0]].kw == "WITH":
            cut = sig[0] + 1
            if len(sig) > 1 and main_tokens[sig[1]].kw == "RECURSIVE":
                head = "WITH RECURSIVE"
                cut = sig[1] + 1
            tail = ",\n  " + source(main_tokens[cut:]).strip()
        blocks = ["  %s AS (\n%s\n  )" % (name, _indent(body, "    ", self.dialect)) for name, body in ctes]
        return Compiled(head + "\n" + ",\n".join(blocks) + tail, externals, order, names)

    # ---------------------------------------------------------------- batch

    def relation(self, m, sep: str = ".", prefix: str = "", layout: str = "flat",
                 fold: bool = False, engine: str = "") -> Rel:
        """Where batch mode stores a model or a persisted variable (anything with a .path).

        flat:   one table named after the whole path     "core.backend.retail.Orders"
        schema: the namespace becomes a schema           "core.backend.retail"."Orders"

        BigQuery allows no dot inside a name, so there the parts are joined with "__":
        flat    `core__backend__retail__Orders`  (in the default dataset)
        schema  `core__backend__retail`.`Orders` (the namespace is a dataset)
        """
        dotless = engine == "bigquery"
        if dotless and sep == ".":
            sep = "__"
        if layout == "schema":
            ns = (sep if dotless else ".").join(m.path[:-1])
            return Rel(prefix + ns, m.path[-1], engine) if ns else Rel("", prefix + m.path[-1], engine)
        table = prefix + sep.join(m.path)
        return Rel("", table.lower() if fold and sep != "." else table, engine)

    def build_plan(self, selected: Optional[List[ModuleSource]] = None, sep: str = ".",
                   prefix: str = "", layout: str = "flat", fold: bool = False,
                   targets: Optional[List[Target]] = None, upstream: bool = True,
                   engine: str = "") -> List[Step]:
        """One step per table, in an order where inputs come first.

        `selected` picks files, `targets` picks single tables. With `upstream`
        the tables they read are built too.
        """
        all_t = self.targets()
        rel_of = lambda t: self.relation(t, sep, prefix, layout, fold, engine)
        namer = lambda t: rel_of(t).ref(self.dialect)  # inside the files' own SQL
        if targets is not None:
            wanted = list(targets)
        elif selected:
            wanted = []
            for m in selected:
                mine = [t for t in all_t.values() if t.module is m]
                if not mine:
                    raise AsqlError("%s has no query, only constants" % ".".join(m.path), m.file)
                wanted.extend(mine)
        else:
            wanted = list(all_t.values())
        compiled: Dict[Node, Compiled] = {}
        deps: Dict[Node, List[Node]] = {}
        after: Dict[Node, List[Node]] = {}
        todo = list(reversed(wanted))
        while todo:
            t = todo.pop()
            if t.node in compiled:
                continue
            compiled[t.node] = self.compile(t.module, external=namer, root=t.node)
            after[t.node] = self.after_nodes(t)
            deps[t.node] = list(compiled[t.node].externals)
            deps[t.node].extend(n for n in after[t.node] if n not in deps[t.node])
            if upstream:
                todo.extend(all_t[n] for n in deps[t.node])

        plan: List[Step] = []
        state: Dict[Node, int] = {}
        inside = lambda node: [d for d in deps[node] if d in compiled]
        for start in wanted:
            if start.node in state:
                continue
            state[start.node] = 0
            path = [start.node]
            stack = [iter(inside(start.node))]
            while stack:
                node = path[-1]
                pushed = False
                for dep in stack[-1]:
                    st = state.get(dep)
                    if st == 1:
                        continue
                    if st == 0:
                        loop = path[path.index(dep):] + [dep]
                        raise AsqlError("circular reference: " + " -> ".join(all_t[x].label for x in loop),
                                        self.modules[dep[1]].file)
                    state[dep] = 0
                    path.append(dep)
                    stack.append(iter(inside(dep)))
                    pushed = True
                    break
                if not pushed:
                    stack.pop()
                    path.pop()
                    state[node] = 1
                    t = all_t[node]
                    plan.append(Step(t.module, rel_of(t).sql, compiled[node].sql,
                                     [all_t[d].label for d in deps[node]], rel_of(t), t,
                                     [all_t[d].label for d in after[node]]))
        return plan

    def translate(self, sql: str, to: str) -> str:
        """Rewrite compiled SQL for another database."""
        if to == self.dialect:
            return sql
        try:
            return sqlglot.transpile(sql, read=self.dialect, write=to, pretty=True)[0]
        except SqlglotError as e:
            raise AsqlError("can't translate to %s: %s" % (to, e))
        except ValueError:
            raise AsqlError("unknown database dialect '%s'" % to)

    def problems(self) -> List[AsqlError]:
        """Resolve every name in every file and look for circular references.

        One problem per file at most (the first one found in it), so a single run
        shows what is wrong everywhere instead of one mistake at a time.
        """
        found: List[AsqlError] = []
        seen: Set[str] = set()

        def note(e: AsqlError) -> None:
            if str(e) not in seen:
                seen.add(str(e))
                found.append(e)

        for m in self.models():
            try:
                for u in m.uses:
                    if self.lookup(u.path) is None and not any(k[:len(u.path)] == u.path for k in self.modules):
                        name = ".".join(u.path)
                        raise AsqlError("%s %s: nothing lives under %s%s" % (
                            u.word, name, name, self._did_you_mean([name])), m.file, u.line)
                self.walk(self.roots(m))
            except AsqlError as e:
                note(e)
        if not found:
            try:
                self.check_persists()
            except AsqlError as e:
                note(e)
        return found

    def check(self) -> int:
        """Raise the first problem, if there is one. Returns how many models were checked."""
        for e in self.problems():
            raise e
        return len(self.models())

    def check_persists(self) -> None:
        """PERSIST rules that need the whole project: names, AFTER, and the order of the times."""
        seen: Dict[str, Target] = {}
        for t in self.targets().values():
            other = seen.setdefault(t.label.lower(), t)
            if other is t:
                continue
            p = t.persist or other.persist
            if p is None:  # two files: most databases ignore case in table names
                raise AsqlError("%s and %s would be stored as the same table (%s). Table names ignore "
                                "case, so rename one of the files." % (other.module.file, t.module.file, t.label),
                                t.module.file)
            raise AsqlError("PERSIST %s would write the table %s, which is also the file %s. "
                            "Rename one of them." % (p.name, t.label, (other if t.persist else t).module.file),
                            (t if t.persist else other).module.file, p.line)
        if not any(m.persists for m in self.models()):
            return
        for m in self.models():
            if m.persists and m.query is None and (m.expects or m.build):
                line = m.expects[0].line if m.expects else m.build.line
                raise AsqlError("EXPECT and BUILD describe the file's own table, but this file only "
                                "persists variables. End it with a query, or remove them.", m.file, line)
        steps = {s.label: s for s in self.build_plan()}
        for s in steps.values():
            p = s.persist
            if p is None or p.at is None:
                continue
            for dep in s.deps:
                q = steps[dep].persist
                if q is not None and q.at is not None and q.at > p.at:
                    raise AsqlError(
                        "%s is refreshed at %02d:%02d, but it %s %s, which is refreshed later, at %02d:%02d. "
                        "Move one of the times." % ((p.name,) + divmod(p.at, 60) + (
                            "comes after" if dep in s.after else "reads", dep) + divmod(q.at, 60)),
                        s.module.file, p.line)
