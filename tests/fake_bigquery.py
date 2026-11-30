"""A stand-in for google.cloud.bigquery.Client, so the BigQuery tests run with no account.

It runs GoogleSQL on an in-memory DuckDB (a dataset is a schema) and refuses the
things the real BigQuery refuses that ASQL has to work around:

- BEGIN / COMMIT / ROLLBACK and CREATE TEMP TABLE outside a script
- a view whose query names a table without its dataset
- a dot (or other odd character) in a table name, anything but letters, digits, _ in a dataset
- CREATE OR REPLACE ... CLONE, and replacing a view with a table or a table with a view
- "double quoted" names: in GoogleSQL those are text

It shows that ASQL sends statements in the right order and that they parse as
GoogleSQL. It can't show that BigQuery accepts them; only a real project can.
"""
import re

import duckdb
import sqlglot
from google.api_core.exceptions import BadRequest, NotFound
from sqlglot import exp
from sqlglot.errors import SqlglotError


class _Field:
    def __init__(self, name):
        self.name = name


class _Row(tuple):
    def values(self):
        return tuple(self)


class _Result(list):
    def __init__(self, rows=(), names=()):
        super().__init__(_Row(r) for r in rows)
        self.schema = [_Field(n) for n in names]


class _Found:
    def __init__(self, table_type, location="US"):
        self.table_type = table_type
        self.location = location


class _Job:
    def __init__(self, client, sql, config):
        self._client, self._sql, self._config = client, sql, config
        self._properties = {}
        if getattr(config, "dry_run", False):  # the real client reports a dry run's errors at once
            names = client._dry(sql, self._home())
            self._properties = {"statistics": {"query": {"schema": {"fields": [{"name": n} for n in names]}}}}

    def _home(self):
        ref = getattr(self._config, "default_dataset", None)
        return ref.dataset_id if ref is not None else None

    def result(self):
        return self._client._script(self._sql, self._home())


class FakeBigQuery:
    def __init__(self, project="proj", location="US"):
        self.project = project
        self.location = location
        self.db = duckdb.connect()
        self.jobs = []  # every statement sent, in order
        self.dry_runs = []

    # ------------------------------------------------------------ the API

    def query(self, sql, job_config=None, **_):
        (self.dry_runs if getattr(job_config, "dry_run", False) else self.jobs).append(sql)
        return _Job(self, sql, job_config)

    def get_dataset(self, ref):
        if not self._one("SELECT 1 FROM information_schema.schemata WHERE schema_name = ?", ref.dataset_id):
            raise NotFound("Not found: Dataset %s:%s" % (self.project, ref.dataset_id))
        return _Found(None, self.location)

    def get_table(self, ref):
        row = self._one("SELECT table_type FROM information_schema.tables WHERE table_schema = ? "
                        "AND table_name = ?", ref.dataset_id, ref.table_id)
        if not row:
            raise NotFound("Not found: Table %s:%s.%s" % (self.project, ref.dataset_id, ref.table_id))
        return _Found("VIEW" if "VIEW" in row[0] else "TABLE")

    # ----------------------------------------------------------- inside

    def _one(self, sql, *args):
        return self.db.execute(sql, list(args)).fetchone()

    def _parse(self, sql):
        before = None
        for token in sqlglot.tokenize(sql, dialect="bigquery"):
            if token.token_type.name == "STRING" and before in ("FROM", "JOIN", "TABLE", "INTO", "VIEW", "UPDATE"):
                raise BadRequest('Syntax error: Unexpected string literal "%s"' % token.text)
            before = token.token_type.name
        try:
            return [t for t in sqlglot.parse(sql, dialect="bigquery") if t is not None]
        except SqlglotError as e:
            raise BadRequest("Syntax error: %s" % str(e).split("\n")[0])

    def _catalog(self, sql):
        """`region-us`.INFORMATION_SCHEMA.X or `dataset`.INFORMATION_SCHEMA.X"""
        m = re.search(r"`([^`]+)`\.INFORMATION_SCHEMA\.(\w+)", sql)
        if not m:
            return None
        where = "table_schema NOT IN ('main', 'information_schema', 'pg_catalog')"
        if not m.group(1).startswith("region-"):
            where += " AND table_schema = '%s'" % m.group(1)
        return sql.replace(m.group(0), "(SELECT * FROM information_schema.%s WHERE %s) AS i"
                           % (m.group(2).lower(), where))

    def _place(self, tree, home):
        """Give every table its dataset, the way the job's default dataset does."""
        local = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        for table in tree.find_all(exp.Table):
            if table.args.get("db") or not table.name or table.name.lower() in local:
                continue
            if home is None:
                raise BadRequest('Table "%s" must be qualified with a dataset' % table.name)
            table.set("db", exp.to_identifier(home, quoted=True))

    def _kind(self, table):
        row = self._one("SELECT table_type FROM information_schema.tables WHERE table_schema = ? "
                        "AND table_name = ?", table.db, table.name)
        return None if not row else ("VIEW" if "VIEW" in row[0] else "TABLE")

    def _run(self, tree, wants_rows=False):
        sql = tree.sql(dialect="duckdb")
        try:
            cur = self.db.execute(sql)
            if wants_rows and cur.description:
                return _Result(cur.fetchall(), [d[0] for d in cur.description])
            return _Result()
        except duckdb.CatalogException as e:
            raise NotFound("Not found: %s" % str(e).split("\n")[0])
        except duckdb.Error as e:
            raise BadRequest(str(e).split("\n")[0])

    def _dry(self, sql, home):
        trees = self._parse(sql)
        if len(trees) != 1 or not isinstance(trees[0], exp.Query):
            return []
        tree = trees[0]
        self._place(tree, home)
        probe = exp.select("*").from_(tree.subquery("q")).limit(0)
        return [f.name for f in self._run(probe, True).schema]

    def _script(self, sql, home):
        catalog = self._catalog(sql)
        if catalog:  # plain enough to run as it is
            cur = self.db.execute(catalog)
            return _Result(cur.fetchall(), [d[0] for d in cur.description])
        trees = self._parse(sql)
        last = _Result()
        for tree in trees:
            last = self._statement(tree, home, in_script=len(trees) > 1)
        return last

    def _statement(self, tree, home, in_script):
        if isinstance(tree, (exp.Transaction, exp.Commit, exp.Rollback)) or \
                re.match(r"\s*(BEGIN|COMMIT|ROLLBACK)\b", tree.sql(), re.I):
            if not in_script:
                raise BadRequest("Transaction control statements are supported only in scripts or sessions")
            return self._run(tree)
        if isinstance(tree, exp.Create):
            return self._create(tree, home, in_script)
        self._place(tree, home)
        return self._run(tree, isinstance(tree, exp.Query))

    def _create(self, tree, home, in_script):
        kind = (tree.args.get("kind") or "").upper()
        target = tree.find(exp.Table)
        if kind == "SCHEMA":
            name = target.name or target.db
            if not re.match(r"\w+$", name, re.ASCII):
                raise BadRequest("Invalid dataset ID \"%s\"" % name)
            self.db.execute('CREATE SCHEMA IF NOT EXISTS "%s"' % name)
            return _Result()
        if any(isinstance(p, exp.TemporaryProperty) for p in tree.find_all(exp.Property)) and not in_script:
            raise BadRequest("Use of CREATE TEMPORARY TABLE requires a script or session")
        if kind == "VIEW":
            local = {c.alias_or_name.lower() for c in tree.expression.find_all(exp.CTE)}
            for table in tree.expression.find_all(exp.Table):
                if not table.args.get("db") and table.name.lower() not in local:
                    raise BadRequest("A reference inside of a view must be qualified with a dataset: %s"
                                     % table.name)
        self._place(tree, home)
        if not re.match(r"[\w\- ]+$", target.name):
            raise BadRequest("Invalid table ID \"%s\"" % target.name)
        if not re.match(r"\w+$", target.db, re.ASCII):
            raise BadRequest("Invalid dataset ID \"%s\"" % target.db)
        there = self._kind(target)
        if there and there != kind:
            raise BadRequest("%s.%s already exists as a %s" % (target.db, target.name, there.lower()))
        clone = tree.args.get("clone")
        if clone is not None:
            if tree.args.get("replace") and not clone.args.get("copy"):
                raise BadRequest("Syntax error: CREATE OR REPLACE is not documented with CLONE")
            source = clone.this
            if self._kind(source) != "TABLE":
                raise BadRequest("Only a table can be cloned or copied: %s" % source.name)
            tree = exp.Create(this=target, kind="TABLE", replace=tree.args.get("replace"),
                              expression=exp.select("*").from_(source))
        return self._run(tree)
