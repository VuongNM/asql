"""Runs compiled SQL on SQLite (built in), DuckDB, Postgres or BigQuery."""
from __future__ import annotations

import itertools
import os
import re
import sqlite3
from typing import Dict, List, Optional, Tuple

from .lexer import AsqlError


def kind_of(db: Optional[str]) -> str:
    """Which engine a database setting means."""
    if db and db.startswith(("postgres://", "postgresql://")):
        return "postgres"
    if db and db.startswith("bigquery://"):
        return "bigquery"
    if db and db.endswith((".duckdb", ".ddb")):
        return "duckdb"
    return "sqlite"


def mask(db: str) -> str:
    """A database setting that is safe to print: no password, wherever the URL keeps it."""
    if "://" not in db:
        return db
    scheme, rest = db.split("://", 1)
    cut = min((i for i in (rest.find("/"), rest.find("?")) if i >= 0), default=len(rest))
    host, tail = rest[:cut], rest[cut:]
    if "@" in host:
        who, at = host.rsplit("@", 1)  # a password may hold an @ of its own
        if ":" in who:
            host = who.split(":", 1)[0] + ":***@" + at
    tail = re.sub(r"(?i)\b(password|passwd|pwd)=[^&\s]*", r"\1=***", tail)
    return scheme + "://" + host + tail


def lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def bigquery_target(db: Optional[str]) -> Tuple[str, str, Dict[str, str]]:
    """bigquery://project/dataset?location=EU  ->  (project, dataset, options).

    The project can be left out (bigquery:///dataset) to use the one you are signed in to.
    """
    m = re.match(r"bigquery://([^/?]*)/?([^/?]*)(?:\?(.*))?$", db or "")
    if not m or not m.group(2):
        raise AsqlError("a BigQuery database is written bigquery://project/dataset. "
                        "The dataset is where tables go when a query names no other.")
    if not re.match(r"\w+$", m.group(2), re.ASCII):
        raise AsqlError("'%s' can't be a BigQuery dataset: only letters, digits and _ are allowed" % m.group(2))
    options = dict(pair.split("=", 1) for pair in (m.group(3) or "").split("&") if "=" in pair)
    unknown = sorted(set(options) - {"location", "credentials"})
    if unknown:
        raise AsqlError("unknown BigQuery option '%s' (use location or credentials)" % unknown[0])
    return m.group(1), m.group(2), options


class _Rows:
    """Makes a BigQuery result look like a database cursor."""

    def __init__(self, result):
        fields = list(getattr(result, "schema", None) or [])
        self.description = [(f.name,) for f in fields] or None
        self._rows = iter(result) if fields else iter(())

    def fetchall(self) -> list:
        return [tuple(r.values()) for r in self._rows]

    def fetchmany(self, n: int) -> list:
        return [tuple(r.values()) for r in itertools.islice(self._rows, n)]


class Engine:
    def __init__(self, db: Optional[str] = None, kind: Optional[str] = None, client=None):
        """`client` is only for BigQuery: an already made google.cloud.bigquery.Client (tests pass a stand-in)."""
        self.db = db or ":memory:"
        self.kind = kind or kind_of(self.db)
        # What to print: never show a password.
        self.label = mask(self.db)
        if "://" not in self.db and self.db != ":memory:":
            near = os.path.relpath(self.db)     # a file under the current folder reads better without the full path
            self.label = self.db if near.startswith("..") else near
        if self.kind == "duckdb":
            try:
                import duckdb
            except ImportError:
                raise AsqlError("DuckDB is not installed. Run: pip install duckdb")
            try:
                self.con = duckdb.connect(self.db)
            except (duckdb.Error, OSError) as e:
                raise AsqlError("can't open %s: %s" % (self.label, str(e).strip().split("\n")[0]))
            self._errors = (duckdb.Error,)
            self.default_schema = "main"
        elif self.kind == "sqlite":
            try:
                self.con = sqlite3.connect(self.db, isolation_level=None)  # we manage transactions
                self.con.execute("PRAGMA legacy_alter_table = ON")  # let a table be swapped under a view
            except sqlite3.Error as e:
                raise AsqlError("can't open %s: %s. Check that the folder exists and the file is a "
                                "SQLite database." % (self.label, e))
            self._errors = (sqlite3.Error,)
            self.default_schema = ""
        elif self.kind == "postgres":
            try:
                import psycopg2
            except ImportError:
                raise AsqlError("The Postgres driver is not installed. Run: pip install psycopg2-binary")
            try:
                self.con = psycopg2.connect(self.db)
            except psycopg2.Error as e:
                raise AsqlError("can't connect to %s: %s" % (self.label, str(e).strip().split("\n")[0]))
            self.con.autocommit = True  # we send BEGIN / COMMIT ourselves
            self._errors = (psycopg2.Error,)
            self.default_schema = self.query("SELECT current_schema()")[1][0][0] or "public"
        elif self.kind == "bigquery":
            self._connect_bigquery(client)
        else:
            raise AsqlError("unknown engine '%s' (use sqlite, duckdb, postgres or bigquery)" % self.kind)

    def _connect_bigquery(self, client) -> None:
        project, dataset, options = bigquery_target(self.db)
        try:
            from google.api_core.exceptions import GoogleAPIError, NotFound
            from google.auth.exceptions import GoogleAuthError
            from google.cloud import bigquery
        except ImportError:
            raise AsqlError("The BigQuery client is not installed. Run: pip install google-cloud-bigquery")
        self._bq = bigquery
        self._missing = NotFound
        self._errors = (GoogleAPIError, GoogleAuthError)
        self.location = options.get("location")
        if client is None:
            given = {k: v for k, v in (("project", project), ("location", self.location)) if v}
            try:
                if options.get("credentials"):
                    client = bigquery.Client.from_service_account_json(
                        os.path.expanduser(options["credentials"]), **given)
                else:
                    client = bigquery.Client(**given)
            except (GoogleAuthError, OSError, ValueError) as e:
                raise AsqlError("can't sign in to BigQuery: %s. Run  gcloud auth application-default login  "
                                "or add ?credentials=key.json to the db setting." % self._why(e))
        self.con = client
        self.project = project or client.project
        self.default_schema = dataset  # tables written without a dataset live here
        self.label = "bigquery://%s/%s" % (self.project, dataset)

    def _job(self, sql: str, **settings):
        home = self._bq.DatasetReference(self.project, self.default_schema)
        return self.con.query(sql, job_config=self._bq.QueryJobConfig(default_dataset=home, **settings))

    def _table_ref(self, schema: str, table: str):
        return self._bq.TableReference(
            self._bq.DatasetReference(self.project, schema or self.default_schema), table)

    # -------------------------------------------------------------- quoting

    def ident(self, name: str) -> str:
        """A table or dataset name, quoted the way this database wants it."""
        if self.kind == "bigquery":
            return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"
        return ident(name)

    def lit(self, value: str) -> str:
        """A text value. BigQuery escapes with a backslash, the others double the quote."""
        if self.kind == "bigquery":
            for raw, safe in (("\\", "\\\\"), ("'", "\\'"), ("\n", "\\n"), ("\r", "\\r")):
                value = value.replace(raw, safe)
            return "'" + value + "'"
        return lit(value)

    # ------------------------------------------------------------- running

    def _run(self, sql: str):
        if self.kind == "bigquery":
            return _Rows(self._job(sql).result())
        if self.kind == "postgres":
            cur = self.con.cursor()
            cur.execute(sql)
            return cur
        return self.con.execute(sql)

    def _why(self, e: Exception) -> str:
        lines = [l for l in str(e).strip().split("\n") if l.strip()]
        text = lines[0] if lines else type(e).__name__
        if self.kind == "bigquery":  # "400 Syntax error ..." and a trailing job link
            text = re.sub(r"^\d{3} ", "", text)
            text = re.sub(r"^(GET|POST|PUT|DELETE) \S+: ", "", text)
        detail = next((l.strip() for l in lines[1:] if l.startswith(("DETAIL", "HINT"))), "")
        return text + (" (" + detail + ")" if detail else "")

    def query(self, sql: str, limit: Optional[int] = None) -> Tuple[List[str], list]:
        try:
            cur = self._run(sql)
            cols = [d[0] for d in cur.description] if cur.description else []
            if not cols:
                return [], []
            rows = cur.fetchmany(limit) if limit else cur.fetchall()
            return cols, rows
        except self._errors as e:
            raise AsqlError("the database rejected the query: %s" % self._why(e))

    def close(self) -> None:
        """Let go of the database. DuckDB allows one writer per file, so a long-running watcher
        must not keep its connection between rounds."""
        try:
            self.con.close()
        except Exception:
            pass

    def execute(self, sql: str) -> None:
        try:
            self._run(sql)
        except self._errors as e:
            raise AsqlError("the database rejected the statement: %s" % self._why(e))

    def try_execute(self, sql: str) -> bool:
        try:
            self._run(sql)
            return True
        except self._errors:
            return False

    def script(self, sql: str) -> None:
        try:
            if self.kind == "sqlite":
                self.con.executescript(sql)
            else:
                self._run(sql)
        except self._errors as e:
            raise AsqlError("the database rejected the script: %s" % self._why(e))

    def batch(self, statements: List[str]) -> None:
        """Several small statements. BigQuery gets them as one job, which saves seconds."""
        if self.kind == "bigquery":
            self.script(";\n".join(statements))
        else:
            for sql in statements:
                self.execute(sql)

    def create_schema(self, name: str) -> None:
        where = ' OPTIONS(location="%s")' % self.location if self.kind == "bigquery" and self.location else ""
        self.execute("CREATE SCHEMA IF NOT EXISTS %s%s" % (self.ident(name), where))

    def qualify(self, sql: str) -> str:
        """BigQuery only: give every table a dataset. A view can't lean on the default one."""
        import sqlglot
        from sqlglot.errors import SqlglotError
        from sqlglot.optimizer.qualify_tables import qualify_tables
        try:
            tree = sqlglot.parse_one(sql, dialect="bigquery")
            return qualify_tables(tree, db=self.default_schema, dialect="bigquery").sql(
                dialect="bigquery", pretty=True)
        except SqlglotError:
            return sql  # BigQuery will say what is wrong with it

    def begin(self) -> None:
        self.execute("BEGIN")

    def commit(self) -> None:
        self.execute("COMMIT")

    def rollback(self) -> None:
        self.try_execute("ROLLBACK")

    # ------------------------------------------------------------- catalog

    def relation_kind(self, schema: str, table: str) -> Optional[str]:
        """'table', 'view' or None, for a name exactly as stored. schema "" = the default one."""
        if self.kind == "bigquery":
            try:
                found = self.con.get_table(self._table_ref(schema, table))
            except self._missing:
                return None
            except self._errors as e:
                raise AsqlError("can't look up %s in BigQuery: %s" % (table, self._why(e)))
            return "view" if "VIEW" in (found.table_type or "").upper() else "table"
        if self.kind == "sqlite":
            rows = self.query("SELECT type FROM sqlite_master WHERE name = %s AND type IN ('table', 'view')"
                              % lit(table))[1]
        else:
            rows = self.query("SELECT lower(table_type) FROM information_schema.tables "
                              "WHERE table_schema = %s AND table_name = %s"
                              % (lit(schema or self.default_schema), lit(table)))[1]
        if not rows:
            return None
        return "view" if "view" in rows[0][0] else "table"

    def column_signature(self, schema: str, table: str) -> List[Tuple[str, str]]:
        """[(column, exact type)] of a stored table."""
        if self.kind == "postgres":
            full = (ident(schema) + "." if schema else "") + ident(table)
            return [(r[0], r[1]) for r in self.query(
                "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                "WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                "ORDER BY a.attnum" % lit(full))[1]]
        if self.kind == "sqlite":
            return [(r[1], r[2] or "") for r in self.query("PRAGMA table_info(%s)" % ident(table))[1]]
        return [(r[0], r[1]) for r in self.query(
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = %s "
            "AND table_name = %s ORDER BY ordinal_position" % (lit(schema or self.default_schema), lit(table)))[1]]

    def columns(self, sql: str) -> List[str]:
        if self.kind == "bigquery":  # a dry run reads nothing and costs nothing
            try:
                job = self._job(sql, dry_run=True, use_query_cache=False)
                fields = getattr(job, "schema", None)
                if fields is not None:
                    return [f.name for f in fields]
                stats = job._properties.get("statistics", {}).get("query", {})
                return [f["name"] for f in stats.get("schema", {}).get("fields", [])]
            except self._errors as e:
                raise AsqlError("the database rejected the query: %s" % self._why(e))
        return self.query("SELECT * FROM (\n%s\n) AS q LIMIT 0" % sql)[0]

    _USER_SCHEMAS = ("table_schema NOT IN ('information_schema', 'pg_catalog', 'temp') "
                     "AND table_schema NOT LIKE 'pg\\_%' ESCAPE '\\'")

    def _bigquery_catalog(self, view: str, columns: str, order: str) -> list:
        """INFORMATION_SCHEMA rows for every dataset in the region, or only ours if that isn't allowed."""
        try:
            region = self.con.get_dataset(self._bq.DatasetReference(self.project, self.default_schema)).location
        except self._missing:
            return []  # the dataset is not there yet, so it holds nothing
        except self._errors as e:
            raise AsqlError("can't read dataset %s: %s" % (self.default_schema, self._why(e)))
        text = "SELECT %s FROM %s.INFORMATION_SCHEMA.%s ORDER BY %s"
        if region:
            try:
                return self.query(text % (columns, "`region-%s`" % region.lower(), view, order))[1]
            except AsqlError:
                pass
        return self.query(text % (columns, self.ident(self.default_schema), view, order))[1]

    def schema(self) -> Dict[str, List[Tuple[str, str]]]:
        """Columns of every table and view: {"table" or "schema.table" (lower-case): [(column, type)]}."""
        out: Dict[str, List[Tuple[str, str]]] = {}
        if self.kind == "sqlite":
            for name, _ in self.tables():
                if name.startswith("_asql_"):
                    continue
                rows = self.query("PRAGMA table_info(%s)" % ident(name))[1]
                out[name.lower()] = [(r[1], r[2] or "") for r in rows]
            return out
        if self.kind == "bigquery":
            rows = self._bigquery_catalog("COLUMNS", "table_schema, table_name, column_name, data_type",
                                          "table_schema, table_name, ordinal_position")
        else:
            rows = self.query("SELECT table_schema, table_name, column_name, data_type "
                              "FROM information_schema.columns WHERE %s "
                              "ORDER BY table_schema, table_name, ordinal_position" % self._USER_SCHEMAS)[1]
        for schema, table, col, typ in rows:
            if table.startswith("_asql_"):
                continue
            key = table if schema == self.default_schema else schema + "." + table
            out.setdefault(key.lower(), []).append((col, typ))
        return out

    def tables(self) -> List[Tuple[str, str]]:
        """[(name or schema.name, 'table' | 'view')]"""
        if self.kind == "sqlite":
            rows = self.query("SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
                              "AND name NOT LIKE 'sqlite_%' ORDER BY name")[1]
            return [(r[0], r[1]) for r in rows]
        if self.kind == "bigquery":
            rows = self._bigquery_catalog("TABLES", "table_schema, table_name, lower(table_type)",
                                          "table_schema, table_name")
        else:
            rows = self.query("SELECT table_schema, table_name, lower(table_type) FROM information_schema.tables "
                              "WHERE %s ORDER BY table_schema, table_name" % self._USER_SCHEMAS)[1]
        return [(t if s == self.default_schema else s + "." + t, "view" if "view" in k else "table")
                for s, t, k in rows]


def _cell(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, float):
        if v != v:
            return "NaN"
        if v == int(v) and abs(v) < 1e15:
            return "%d" % v
        # six decimals for everyday numbers, but never show a small one as 0
        return ("%.6f" % v).rstrip("0").rstrip(".") if 1e-4 <= abs(v) < 1e15 else "%.6g" % v
    s = str(v).replace("\n", " ")
    return s if len(s) <= 60 else s[:57] + "..."


def format_table(cols: List[str], rows: list, more: bool = False) -> str:
    if not cols:
        return "(no columns)"
    cells = [[_cell(v) for v in row] for row in rows]
    widths = [len(c) for c in cols]
    for row in cells:
        for i, v in enumerate(row):
            widths[i] = max(widths[i], len(v))
    numeric = [bool(rows) and all(isinstance(r[i], (int, float)) or r[i] is None for r in rows)
               for i in range(len(cols))]

    def line(values):
        out = []
        for i, v in enumerate(values):
            out.append(v.rjust(widths[i]) if numeric[i] else v.ljust(widths[i]))
        return " " + " | ".join(out).rstrip()

    out = [line(cols), "-" + "-+-".join("-" * w for w in widths) + "-"]
    out.extend(line(r) for r in cells)
    n = len(rows)
    out.append("(%d row%s%s)" % (n, "" if n == 1 else "s", ", more not shown" if more else ""))
    return "\n".join(out)
