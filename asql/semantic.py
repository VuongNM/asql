"""Static checks that need to understand the SQL: tables, columns, types, lineage.

Nothing here runs a query. Given the columns of the real tables (from the
database or a schema file), it works out the columns and types of every LET
and every model, and reports names that don't exist with file and line.
"""
from __future__ import annotations

import difflib
import re
from typing import Dict, List, Optional, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, OptimizeError, SqlglotError
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.schema import MappingSchema

from .expect import SELF, expectation_text, scratch_for
from .lexer import AsqlError
from .parser import Decl, Expect, ModuleSource
from .project import SCRATCH_KEY, Node, Project, _is_atomic, bound_to_cte, safe_name

# Columns every table has without declaring them. We can't check them, so we don't complain.
PSEUDO_COLUMNS = {"rowid", "oid", "_rowid_", "ctid", "xmin", "xmax", "cmin", "cmax", "tableoid",
                  "_partitiontime", "_partitiondate", "_table_suffix", "_file_name"}
SYSTEM_SCHEMAS = {"information_schema", "pg_catalog", "sqlite_temp", "temp", "system"}

Columns = List[Tuple[str, str]]  # (name, type)
Sources = Dict[str, Columns]  # real table (lower-case) -> columns


def schema_from_sql(text: str, dialect: str = "sqlite") -> Sources:
    """Read CREATE TABLE statements into {table: [(column, type)]}."""
    out: Sources = {}
    for stmt in sqlglot.parse(text, dialect=dialect, error_level=ErrorLevel.IGNORE):
        if not isinstance(stmt, exp.Create) or not isinstance(stmt.this, exp.Schema):
            continue
        table = stmt.this.this
        cols = []
        for d in stmt.this.expressions:
            if isinstance(d, exp.ColumnDef):
                kind = d.args.get("kind")
                cols.append((d.name, kind.sql(dialect=dialect) if kind else ""))
        if isinstance(table, exp.Table) and cols:
            # raw.events stays raw.events; a table with no schema is looked up in the default one
            out[((table.db + ".") if table.db else "") .lower() + table.name.lower()] = cols
    return out


def _suggest(name: str, options) -> str:
    spelled = {}
    for o in options:
        spelled.setdefault(o.lower(), o)    # suggest the name the way it is written
    hit = difflib.get_close_matches(name.lower(), list(spelled), n=1, cutoff=0.6)
    return ". Did you mean %s?" % spelled[hit[0]] if hit else ""


class Checker:
    def __init__(self, project: Project, sources: Optional[Sources] = None,
                 default_schema: Optional[str] = None):
        self.project = project
        self.dialect = project.dialect
        # A table written without a schema lives here ("public" on Postgres).
        self.home = (default_schema or ("public" if self.dialect == "postgres" else "main")).lower()
        self.sources = sources  # None = we know nothing about real tables
        self.errors: List[AsqlError] = []
        self._cols: Dict[Node, Optional[Columns]] = {}
        self._types: Dict[str, str] = {}

    # ------------------------------------------------------------ plumbing

    def _safe_type(self, t: str) -> str:
        if t not in self._types:
            try:
                exp.DataType.build(t, dialect=self.dialect)
                self._types[t] = t
            except Exception:
                self._types[t] = "UNKNOWN"
        return self._types[t] if t else "UNKNOWN"

    def _show_type(self, t) -> str:
        if t is None or t.is_type(exp.DataType.Type.UNKNOWN):
            return "?"
        return t.sql(dialect=self.dialect)

    def _render(self, nid: Node, refs: Dict[Node, str]) -> str:
        """The node's SQL with every model/LET reference replaced by a stand-in name."""
        a = self.project.analyze(nid)
        pieces = [t.text for t in a.tokens]
        for e in sorted(a.edits, key=lambda e: e.start, reverse=True):
            if e.kind == "table":
                name = refs.setdefault(e.target, "asql_ref_%d" % len(refs))
                text = name if e.has_alias else "%s AS %s" % (name, safe_name(e.alias, self.dialect))
            elif e.kind == "param":
                text = e.text if _is_atomic(e.text) else "(" + e.text + ")"
            else:
                value = self._render(e.target, refs).strip()
                text = value if _is_atomic(value) else "(" + value + ")"
            pieces[e.start:e.end] = [text]
        return "".join(pieces)

    def _fail(self, nid: Node, line: Optional[int], message: str) -> None:
        m = self.project.modules[nid[1]]
        self.errors.append(AsqlError(message, m.file, line))

    # -------------------------------------------------------------- checks

    def columns(self, nid: Node) -> Optional[Columns]:
        """Output columns of a model or LET, or None when they can't be known."""
        if nid in self._cols:
            return self._cols[nid]
        try:
            # Inputs first, so nothing below recurses deeply; stop at what is already known.
            order = self.project.walk([nid], lambda n: n in self._cols)[0]
        except AsqlError as e:
            self._cols[nid] = None
            self.errors.append(e)
            return None
        for n in order:
            if n in self._cols or n[0] == "c":
                continue
            self._cols[n] = None
            try:
                self._cols[n] = self._columns(n)
            except AsqlError as e:
                self.errors.append(e)
            except (SqlglotError, RecursionError, KeyError, AttributeError, TypeError, ValueError):
                pass  # the parser gave up on this one: unknown, not an error
        return self._cols.get(nid)

    def _columns(self, nid: Node) -> Optional[Columns]:
        project = self.project
        analysis = project.analyze(nid)
        first_line = analysis.tokens[0].line
        refs: Dict[Node, str] = {}
        text = self._render(nid, refs)
        tree = sqlglot.parse_one(text, dialect=self.dialect)

        home = self.home
        schema, known = self._real_tables()
        for target, name in refs.items():
            cols = self.columns(target)
            if cols is not None:
                schema[home][name] = {c: self._safe_type(t) for c, t in cols}
                known[(home, name)] = [c for c, _ in cols]
        schema = {db: tables for db, tables in schema.items() if tables}  # the parser rejects empty levels
        where = lambda table: ((table.db or home).lower(), table.name.lower())

        def line_of(node) -> int:
            ident = node.this if isinstance(node, (exp.Column, exp.Table)) else node
            return first_line + (getattr(ident, "meta", {}).get("line") or 1) - 1

        before = len(self.errors)
        if self.sources is not None:
            for table in tree.find_all(exp.Table):
                name = table.name.lower()
                local = not table.db and (bound_to_cte(table) or name in refs.values())
                if (not isinstance(table.this, exp.Identifier) or where(table) in known or local
                        or table.catalog):
                    continue
                # The database's own catalog, and files read as tables ('data/part.parquet').
                if table.db.lower() in SYSTEM_SCHEMAS or name.startswith(("sqlite_", "pg_")) \
                        or (table.this.args.get("quoted") and ("/" in name or "." in name)):
                    continue
                shown = (table.db + "." if table.db else "") + table.name
                options = list(self.sources) + [".".join(m.path) for m in project.models()]
                self._fail(nid, line_of(table), "there is no table named %s%s"
                           % (shown, _suggest(shown, options)))
        if len(self.errors) > before:
            return None

        self._check_hidden_columns(nid, analysis, tree, refs, known, where)
        if len(self.errors) > before:
            return None

        try:
            tree = qualify(tree, db=home, schema=schema, dialect=self.dialect,
                           validate_qualify_columns=False, quote_identifiers=False, identify=False)
        except OptimizeError as e:
            m = re.match(r"Unknown column: (\w+)", str(e))
            if not m:
                self._fail(nid, first_line, str(e))
                return None
            name = m.group(1)
            if name.lower() in PSEUDO_COLUMNS:
                return None  # real, but nothing we can know the type of
            col = next((c for c in tree.find_all(exp.Column) if c.name.lower() == name.lower()), None)
            self._fail(nid, line_of(col) if col is not None else first_line,
                       "there is no column named %s%s" % (name, self._where(col, tree, known, where)))
            return None

        def source_columns(scope: Scope, alias: str) -> Optional[List[str]]:
            src = scope.sources.get(alias)
            if isinstance(src, exp.Table):
                return known.get(where(src))
            if isinstance(src, Scope):
                if src.expression.is_star:
                    return None
                return [n.lower() for n in src.expression.named_selects]
            return None

        for scope in traverse_scope(tree):
            chain = [scope]
            while chain[-1].parent is not None:
                chain.append(chain[-1].parent)
            visible = {}
            for sc in chain:
                for alias in sc.sources:
                    visible.setdefault(alias, source_columns(sc, alias))
            anything_unknown = any(cols is None for cols in visible.values()) or not visible
            for col in scope.unqualified_columns:
                if anything_unknown:
                    continue
                holders = [a for a, cols in visible.items() if col.name.lower() in cols]
                if not holders and col.name.lower() in PSEUDO_COLUMNS:
                    continue
                if len(holders) > 1:
                    self._fail(nid, line_of(col), "%s is in both %s. Write %s.%s."
                               % (col.name, " and ".join(sorted(holders)), sorted(holders)[0], col.name))
                elif not holders:
                    every = [c for cols in visible.values() for c in cols]
                    have = "; ".join("%s has %s" % (a, ", ".join(cols)) for a, cols in visible.items())
                    self._fail(nid, line_of(col), "there is no column named %s%s (%s)"
                               % (col.name, _suggest(col.name, every), have))
            for col in scope.external_columns:
                if col.table and col.table not in visible and not scope.is_correlated_subquery:
                    self._fail(nid, line_of(col), "%s.%s: nothing here is called %s%s"
                               % (col.table, col.name, col.table, _suggest(col.table, list(visible))))
        if len(self.errors) > before:
            return None

        if tree.is_star or any(isinstance(s, exp.Star) or s.is_star for s in tree.selects):
            return None
        tree = annotate_types(tree, schema=MappingSchema(schema, dialect=self.dialect), dialect=self.dialect)
        cols = [(s.alias_or_name, self._show_type(s.type)) for s in tree.selects]
        seen = set()
        for name, _ in cols:
            if name.lower() in seen and nid[0] == "m":
                self._fail(nid, first_line, "the result has two columns named %s. Rename one with AS." % name)
            seen.add(name.lower())
        return cols

    def _check_hidden_columns(self, nid: Node, analysis, tree, refs, known, where) -> None:
        """A bare name that is both a constant and a column of a table read here would quietly
        become the constant's value. That is never what the query meant to say, so stop."""
        columns: Dict[str, str] = {}
        back = {stand_in: node for node, stand_in in refs.items()}
        for table in tree.find_all(exp.Table):
            for c in known.get(where(table)) or ():
                columns.setdefault(c.lower(), table.alias_or_name)
        told = set()
        for e in analysis.edits:
            if e.kind != "const" or e.end - e.start != 1:
                continue
            word = analysis.tokens[e.start].text
            if word.lower() not in columns or (e.line, word.lower()) in told:
                continue
            told.add((e.line, word.lower()))  # once per line, however often the name appears on it
            owner = columns[word.lower()]
            owner = self.project.display(back[owner]) if owner in back else owner
            self._fail(nid, e.line, "%s is a column of %s and also the constant %s. Names ignore case, so "
                       "the constant's value would be used for both. Rename the constant, or write the "
                       "column as t.%s." % (word.lower(), owner, self.project.display(e.target), word.lower()))

    def _real_tables(self):
        """The real tables as the parser wants them ({schema: {table: {column: type}}}) and as we do."""
        schema: Dict[str, Dict[str, Dict[str, str]]] = {self.home: {}}
        known: Dict[Tuple[str, str], List[str]] = {}
        for key, cols in (self.sources or {}).items():
            db, _, table = key.rpartition(".")
            if "." in db:
                continue
            db = db or self.home
            schema.setdefault(db, {})[table] = {c: self._safe_type(t) for c, t in cols}
            known[(db, table)] = [c for c, _ in cols]
        return schema, known

    def _where(self, col, tree, known, where) -> str:
        if col is None or not col.table:
            return ""
        for table in tree.find_all(exp.Table):
            if table.alias_or_name.lower() == col.table.lower():
                cols = known.get(where(table))
                if cols:
                    return " in %s%s (it has %s)" % (col.table, _suggest(col.name, cols), ", ".join(cols))
        return " in %s" % col.table

    def check_all(self) -> List[AsqlError]:
        p = self.project
        for m in p.models():
            for d in m.decls:
                if d.kind == "let" and d.params is None:
                    self.columns(p.node_of(m, d))
                elif d.kind == "const" and d.type:
                    self._check_const_type(m, d)
            if p.has_result(m):
                cols = self.columns(("m", m.key))
                for ex in m.expects:
                    self._check_expect(m, ex, cols)
            elif m.expects:
                self.errors.append(AsqlError("EXPECT needs a query to check, but this file has none",
                                             m.file, m.expects[0].line))
        unique, seen = [], set()
        for e in self.errors:
            if str(e) not in seen:
                seen.add(str(e))
                unique.append(e)
        self.errors = unique
        return self.errors

    def _norm_type(self, t: str) -> Optional[str]:
        try:
            return exp.DataType.build(t, dialect=self.dialect).sql(dialect=self.dialect).upper()
        except Exception:
            return None

    def _check_expect(self, m: ModuleSource, ex: Expect, cols: Optional[Columns]) -> None:
        if ex.kind == "columns":
            if cols is None:
                return
            have = {c.lower(): t for c, t in cols}
            want = {c.lower(): t for c, t in ex.columns}
            for c, _ in ex.columns:
                if c.lower() not in have:
                    self.errors.append(AsqlError(
                        "EXPECT COLUMNS lists %s, but the result has no such column%s"
                        % (c, _suggest(c, list(have))), m.file, ex.line))
            for c, _ in cols:
                if c.lower() not in want:
                    self.errors.append(AsqlError(
                        "the result has a column %s that EXPECT COLUMNS does not list" % c, m.file, ex.line))
            for c, declared in ex.columns:
                actual = have.get(c.lower())
                if not declared or not actual or actual == "?":
                    continue
                a, b = self._norm_type(actual), self._norm_type(declared)
                if a and b and a != b:
                    self.errors.append(AsqlError("column %s is %s, but EXPECT COLUMNS says %s"
                                                 % (c, actual, declared), m.file, ex.line))
            return
        before = len(self.errors)
        ctx, _ = scratch_for(self.project, m, expectation_text(ex), ex.line)
        try:
            root = ("m", SCRATCH_KEY)
            mine = [n for n in self.project.walk([root], lambda n: n in self._cols)[0] if n[1] == SCRATCH_KEY]
            self.columns(root)
        except AsqlError as e:
            mine = [("m", SCRATCH_KEY)]
            self.errors.append(e)
        finally:
            ctx.__exit__(None, None, None)
            for n in mine:
                self._cols.pop(n, None)
        for e in self.errors[before:]:
            e.message = e.message.replace(SELF, m.path[-1]).replace(SELF.lower(), m.path[-1])
            e.args = (e.message,)

    def _check_const_type(self, m: ModuleSource, d: Decl) -> None:
        T = exp.DataType
        try:
            declared = T.build(d.type, dialect=self.dialect)
        except Exception:
            self.errors.append(AsqlError("CONST %s: %s is not a type I know" % (d.name, d.type), m.file, d.line))
            return
        try:
            text = self.project.const_text(self.project.node_of(m, d))
            tree = annotate_types(sqlglot.parse_one("SELECT " + text, dialect=self.dialect), dialect=self.dialect)
            value = tree.selects[0].type
        except (AsqlError, SqlglotError):
            return
        if value is None or value.is_type(T.Type.UNKNOWN, T.Type.NULL):
            return
        text_like = value.is_type(*T.TEXT_TYPES)
        if declared.is_type(*T.TEXT_TYPES):
            ok = text_like
        elif declared.is_type(*T.TEMPORAL_TYPES):
            ok = text_like or value.is_type(*T.TEMPORAL_TYPES)
        elif declared.is_type(*T.INTEGER_TYPES):
            ok = value.is_type(*T.INTEGER_TYPES)
        elif declared.is_type(*T.NUMERIC_TYPES):
            ok = value.is_type(*T.NUMERIC_TYPES)
        elif declared.is_type(T.Type.BOOLEAN):
            ok = value.is_type(T.Type.BOOLEAN, *T.INTEGER_TYPES)
        else:
            ok = True
        if not ok:
            self.errors.append(AsqlError("CONST %s is declared %s, but its value %s is %s" % (
                d.name, d.type, text, self._show_type(value)), m.file, d.line))

    # ------------------------------------------------------------- lineage

    def lineage(self, module: ModuleSource, only: Optional[str] = None):
        """[(column, type, [real table.column it comes from], [LETs/models it passes through])]"""
        p = self.project
        if self.sources is None:
            raise AsqlError("lineage needs the columns of the real tables. "
                            "Pass --db, or set schema or db in asql.toml.")
        cols = self.columns(("m", module.key))
        if cols is None:
            if self.errors:
                raise self.errors[0]
            raise AsqlError("the columns of %s can't be worked out" % ".".join(module.path))
        if only is not None:
            match = [c for c in cols if c[0].lower() == only.lower()]
            if not match:
                raise AsqlError("%s has no column named %s%s (it has %s)" % (
                    ".".join(module.path), only, _suggest(only, [c for c, _ in cols]),
                    ", ".join(c for c, _ in cols)))
            cols = match
        compiled = p.compile(module)
        back = {name.lower(): p.display(nid) for nid, name in compiled.names.items()}
        schema = {db: tables for db, tables in self._real_tables()[0].items() if tables}
        from sqlglot.lineage import lineage as trace

        out = []
        for name, typ in cols:
            try:
                root = trace(name, compiled.sql, schema=schema, dialect=self.dialect, db=self.home)
            except SqlglotError as e:
                raise AsqlError("can't trace %s: %s" % (name, e))
            leaves, via = [], []
            for n in root.walk():
                hop = back.get((n.reference_node_name or "").lower())
                if hop and hop not in via:
                    via.append(hop)
                if not n.downstream and isinstance(n.source, exp.Table):
                    db = n.source.db if n.source.db and n.source.db.lower() != self.home else ""
                    leaf = "%s%s.%s" % (db + "." if db else "", n.source.name, n.name.split(".")[-1])
                    if leaf not in leaves:
                        leaves.append(leaf)
            out.append((name, typ, sorted(leaves), via))
        return out
