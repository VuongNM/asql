"""Parser-based checks, functions, typed constants, EXPECT, the build runner and tooling."""
import contextlib
import io
import os
import sqlite3
import unittest

from asql import AsqlError, Engine, Project
from asql import tools
from asql.build import Runner, last_runs
from asql.cli import main, read_config
from asql.expect import run_expectations
from asql.semantic import Checker, schema_from_sql

from test_asql import SEED, Case

SCHEMA = schema_from_sql("""
CREATE TABLE orders (id INTEGER, customer_id INTEGER, status TEXT, amount REAL);
CREATE TABLE customers (id INTEGER, name TEXT);
""")

SHOP = {
    "shop.Orders.asql": """
        -- Clean orders.
        LET orders AS SELECT id AS order_id, customer_id, status, amount FROM orders;
        LET paid AS SELECT * FROM orders WHERE status = 'paid';
        SELECT * FROM orders;
        EXPECT UNIQUE (order_id);
        EXPECT NOT NULL (order_id, customer_id);
        EXPECT amount >= 0;
    """,
    "shop.Customers.asql": "SELECT id AS customer_id, name FROM customers",
    "shop.Revenue.asql": """
        SELECT c.name, sum(p.amount) AS revenue
        FROM Customers c JOIN Orders.paid p ON p.customer_id = c.customer_id
        GROUP BY c.name;
        EXPECT ROWS >= 1;
    """,
    "report.Top.asql": """
        BUILD AS VIEW;
        SELECT name FROM shop.Revenue ORDER BY revenue DESC LIMIT 1
    """,
}


class ProdCase(Case):
    def db(self):
        path = os.path.join(self.dir, "t.sqlite")
        con = sqlite3.connect(path)
        con.executescript(SEED)
        con.commit()
        con.close()
        return path

    def sql(self, path, statement):
        con = sqlite3.connect(path)
        try:
            rows = con.execute(statement).fetchall()
            con.commit()
            return rows
        finally:
            con.close()

    def build(self, project, path, **kw):
        lines = []
        ok = Runner(project, Engine(path), out=lines.append).run(**kw)
        return ok, "\n".join(lines)

    def errors(self, files):
        p = self.project(files)
        p.check()
        return [str(e) for e in Checker(p, SCHEMA).check_all()]


class StaticCheckTest(ProdCase):
    def test_clean_project_has_typed_columns(self):
        p = self.project(SHOP)
        c = Checker(p, SCHEMA)
        self.assertEqual(c.check_all(), [])
        self.assertEqual(c.columns(("m", ("shop", "Revenue"))), [("name", "TEXT"), ("revenue", "REAL")])

    def test_unknown_column_points_at_the_line(self):
        errs = self.errors({"a.R.asql": "LET x AS\nSELECT id,\n       amout\nFROM orders;\nSELECT * FROM x;"})
        self.assertEqual(len(errs), 1)
        self.assertIn("a.R.asql:3: there is no column named amout. Did you mean amount?", errs[0])

    def test_unknown_column_through_a_let(self):
        errs = self.errors({"a.R.asql": "LET x AS SELECT id AS order_id FROM orders;\nSELECT x.nope FROM x;"})
        self.assertIn("a.R.asql:2: there is no column named nope in x", errs[0])

    def test_unknown_table_ambiguous_column_and_unknown_alias(self):
        errs = self.errors({
            "a.T.asql": "SELECT * FROM ordes",
            "a.A.asql": "SELECT id FROM orders o JOIN customers c ON c.id = o.customer_id",
            "a.Z.asql": "SELECT zz.id FROM orders",
        })
        text = "\n".join(errs)
        self.assertIn("there is no table named ordes. Did you mean orders?", text)
        self.assertIn("id is in both c and o. Write c.id.", text)
        self.assertIn("nothing here is called zz", text)

    def test_without_schema_only_what_is_knowable_is_checked(self):
        p = self.project({"a.R.asql": "LET x AS SELECT 1 AS n;\nSELECT m FROM x;",
                          "a.S.asql": "SELECT anything FROM some_table"})
        errs = [str(e) for e in Checker(p, None).check_all()]
        self.assertEqual(len(errs), 1)
        self.assertIn("a.R.asql:2: there is no column named m", errs[0])

    def test_lineage(self):
        p = self.project(SHOP)
        rows = Checker(p, SCHEMA).lineage(p.find("report.Top"), "name")
        self.assertEqual(rows[0][2], ["customers.name"])
        self.assertIn("shop.Revenue", rows[0][3])
        both = Checker(p, SCHEMA).lineage(p.find("shop.Revenue"))
        self.assertEqual([(r[0], r[2]) for r in both], [("name", ["customers.name"]), ("revenue", ["orders.amount"])])

    def test_translate(self):
        p = self.project({"a.R.asql": "SELECT ifnull(name, 'x') AS n, substr(name, 1, 2) AS s FROM customers"})
        out = p.translate(p.compile(p.find("a.R")).sql, "bigquery")
        self.assertIn("COALESCE", out)
        self.assertIn("SUBSTRING", out)
        with self.assertRaises(AsqlError):
            p.translate("SELECT 1", "nosuchdb")


class ScaleTest(ProdCase):
    def test_a_very_long_chain_of_models(self):
        # 600 models, each reading the one before: deeper than Python's recursion limit.
        files = {"c.M0.asql": "SELECT id, amount FROM orders"}
        for i in range(1, 600):
            files["c.M%d.asql" % i] = "LET a AS SELECT id, amount FROM M%d; SELECT id, amount + 1 AS amount FROM a" % (i - 1)
        p = self.project(files)
        self.assertEqual(p.check(), 600)
        last = p.find("c.M599")
        self.assertEqual(self.rows(p, "c.M599")[0], (1, 609.0))
        plan = p.build_plan()
        self.assertEqual([st.module.path[-1] for st in plan[:2]], ["M0", "M1"])
        self.assertEqual(len(plan), 600)
        c = Checker(p, SCHEMA)
        self.assertEqual(c.columns(("m", last.key)), [("id", "INTEGER"), ("amount", "REAL")])
        self.assertEqual(c.errors, [])


class FunctionTest(ProdCase):
    FILES = {"a.R.asql": """
        CONST FLOOR = 10;
        LET above(min_amount, wanted) AS
        SELECT id, amount FROM orders WHERE amount >= min_amount AND status = wanted;
        LET big AS SELECT * FROM above(FLOOR * 2, 'paid');
        SELECT b.id, s.amount FROM big b JOIN above(0, 'paid') s ON s.id = b.id
    """}

    def test_each_call_is_its_own_step(self):
        p = self.project(self.FILES)
        sql = p.compile(p.find("a.R")).sql
        self.assertIn("amount >= (10 * 2) AND status = 'paid'", sql)
        self.assertIn("amount >= 0 AND status = 'paid'", sql)
        self.assertEqual(self.rows(p, "a.R"), [(2, 30.0)])
        self.assertEqual(Checker(p, SCHEMA).check_all(), [])

    def test_wrong_number_of_arguments(self):
        p = self.project({"a.R.asql": "LET f(a, b) AS SELECT a AS x, b AS y; SELECT * FROM f(1)"})
        with self.assertRaises(AsqlError) as cm:
            p.check()
        self.assertIn("f takes 2 arguments (a, b), but got 1", str(cm.exception))

    def test_used_without_arguments(self):
        p = self.project({"a.R.asql": "LET f(a) AS SELECT a AS x; SELECT * FROM f"})
        with self.assertRaises(AsqlError) as cm:
            p.check()
        self.assertIn("f needs arguments: f(a)", str(cm.exception))


class TypedConstTest(ProdCase):
    def test_wrong_type_is_reported(self):
        errs = self.errors({"a.R.asql": "CONST N INTEGER = 'ten';\nCONST D DATE = '2026-01-01';\n"
                                        "CONST R REAL = 3;\nSELECT N AS n, D AS d, R AS r"})
        self.assertEqual(len(errs), 1)
        self.assertIn("a.R.asql:1: CONST N is declared INTEGER, but its value 'ten' is", errs[0])

    def test_set_quotes_text_constants(self):
        p = self.project({"a.R.asql": "CONST DAY DATE = '2026-01-01'; CONST N INTEGER = 1; SELECT DAY AS d, N AS n"})
        p.set_constant("DAY", "2026-12-31")
        p.set_constant("N", "5")
        self.assertEqual(self.rows(p, "a.R"), [("2026-12-31", 5)])


class ExpectTest(ProdCase):
    def test_results(self):
        p = self.project(SHOP)
        e = self.engine()
        self.assertTrue(all(ok for _, ok, _ in run_expectations(p, e, p.find("shop.Orders"))))
        e.execute("INSERT INTO orders VALUES (1, NULL, 'paid', -5)")
        got = {ex.kind + ":" + ",".join(ex.cols): (ok, detail)
               for ex, ok, detail in run_expectations(p, e, p.find("shop.Orders"))}
        self.assertEqual(got["unique:order_id"], (False, "1 value appears more than once"))
        self.assertEqual(got["not_null:order_id,customer_id"], (False, "1 row breaks it"))
        self.assertEqual(got["row:"], (False, "1 row breaks it"))

    def test_expectation_can_read_other_models_and_lets(self):
        p = self.project({
            "s.C.asql": "SELECT id AS customer_id FROM customers",
            "s.O.asql": """
                LET known AS SELECT customer_id FROM C;
                SELECT customer_id FROM orders;
                EXPECT customer_id IN (SELECT customer_id FROM known);
            """})
        e = self.engine()
        self.assertEqual([ok for _, ok, _ in run_expectations(p, e, p.find("s.O"))], [True])
        e.execute("INSERT INTO orders VALUES (9, 77, 'paid', 1)")
        self.assertEqual([ok for _, ok, _ in run_expectations(p, e, p.find("s.O"))], [False])

    def test_static_errors_in_expectations_and_contracts(self):
        errs = "\n".join(self.errors({"a.R.asql": """SELECT id, amount FROM orders;
EXPECT amont >= 0;
EXPECT COLUMNS (id INTEGER, amount TEXT, extra INTEGER);"""}))
        self.assertIn("a.R.asql:2: there is no column named amont. Did you mean amount?", errs)
        self.assertIn("a.R.asql:3: column amount is REAL, but EXPECT COLUMNS says TEXT", errs)
        self.assertIn("a.R.asql:3: EXPECT COLUMNS lists extra, but the result has no such column", errs)

    def test_cli_exit_code(self):
        p = self.project(SHOP)
        path = self.db()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["test", "--root", self.dir, "--db", path]), 0)
            self.sql(path, "INSERT INTO orders VALUES (5, 1, 'paid', -1)")
            self.assertEqual(main(["test", "--root", self.dir, "--db", path]), 1)
        self.assertIn("FAIL  shop.Orders   amount >= 0   (1 row breaks it)", out.getvalue())


class BuildTest(ProdCase):
    def test_failed_check_leaves_the_old_table(self):
        p = self.project(SHOP)
        path = self.db()
        ok, out = self.build(p, path)
        self.assertTrue(ok, out)
        self.assertIn("3 checks ok", out)
        self.assertEqual(self.sql(path, 'SELECT * FROM "report.Top"'), [("An",)])
        self.sql(path, "INSERT INTO orders VALUES (5, 2, 'paid', -1)")
        ok, out = self.build(p, path, keep_going=True)
        self.assertFalse(ok)
        self.assertIn("FAILED   shop.Orders", out)
        self.assertIn("EXPECT amount >= 0: 1 row breaks it", out)
        self.assertEqual(self.sql(path, 'SELECT count(*) FROM "shop.Orders"'), [(4,)])  # old rows
        names = [r[0] for r in self.sql(path, "SELECT name FROM sqlite_master")]
        self.assertFalse([n for n in names if n.endswith("__new")])
        log = {r[1]: r[2] for r in last_runs(Engine(path))}
        self.assertEqual(log["shop.Orders"], "failed")
        self.assertEqual(log["shop.Customers"], "built")

    def test_stop_at_first_failure_then_resume(self):
        p = self.project({"s.A.asql": "SELECT id, amount FROM orders; EXPECT amount >= 0;",
                          "s.B.asql": "SELECT count(*) AS n FROM A",
                          "s.C.asql": "SELECT 1 AS one"})
        path = self.db()
        self.sql(path, "INSERT INTO orders VALUES (5, 2, 'paid', -1)")
        ok, out = self.build(p, path)
        self.assertFalse(ok)
        self.assertIn("FAILED   s.A", out)
        self.assertIn("skipped  s.B  needs s.A", out)
        self.assertIn("skipped  s.C  not run", out)
        ok, out = self.build(p, path, keep_going=True)
        self.assertIn("built    s.C", out)
        self.assertIn("skipped  s.B  needs s.A", out)
        self.sql(path, "DELETE FROM orders WHERE id = 5")
        ok, out = self.build(p, path, changed=True)
        self.assertTrue(ok, out)
        self.assertIn("current  s.C", out)
        self.assertIn("2 built, 1 up to date", out)
        ok, out = self.build(p, path, changed=True)
        self.assertIn("0 built, 3 up to date", out)

    def test_changed_rebuilds_what_depends_on_a_changed_model(self):
        files = dict(SHOP)
        p = self.project(files)
        path = self.db()
        self.build(p, path)
        with open(os.path.join(self.dir, "shop.Customers.asql"), "w") as fh:
            fh.write("SELECT id AS customer_id, upper(name) AS name FROM customers")
        ok, out = self.build(Project(self.dir), path, changed=True)
        self.assertTrue(ok, out)
        self.assertIn("current  shop.Orders", out)
        self.assertIn("built    shop.Customers", out)
        self.assertIn("built    shop.Revenue", out)
        self.assertIn("built    report.Top", out)
        self.assertEqual(self.sql(path, 'SELECT * FROM "report.Top"'), [("AN",)])

    def test_view_keeps_working_after_its_table_is_swapped(self):
        p = self.project(SHOP)
        path = self.db()
        self.build(p, path)
        self.sql(path, "INSERT INTO orders VALUES (6, 2, 'paid', 500)")
        ok, out = self.build(p, path)
        self.assertTrue(ok, out)
        self.assertEqual(self.sql(path, 'SELECT * FROM "report.Top"'), [("Binh",)])
        self.assertEqual(self.sql(path, "SELECT type FROM sqlite_master WHERE name = 'report.Top'"), [("view",)])

    def test_retries(self):
        p = self.project({"s.A.asql": "SELECT id FROM orders"})
        path = self.db()

        class Flaky(Engine):
            failures = 2

            def execute(self, sql):
                if sql.startswith("CREATE TABLE \"s.A__new\"") and Flaky.failures:
                    Flaky.failures -= 1
                    raise AsqlError("database is locked")
                return super().execute(sql)

        lines = []
        self.assertFalse(Runner(p, Flaky(path), out=lines.append).run(retries=1))
        self.assertIn("retry    s.A  (database is locked)", lines[0])
        self.assertIn("FAILED   s.A  database is locked", lines[1])
        Flaky.failures = 1
        lines = []
        self.assertTrue(Runner(p, Flaky(path), out=lines.append).run(retries=1), lines)
        self.assertIn("built    s.A", lines[1])

    def test_incremental(self):
        p = self.project({"s.Log.asql": """
            BUILD AS INCREMENTAL BY id KEY id;
            SELECT id, status, amount FROM orders;
            EXPECT UNIQUE (id);
        """})
        path = self.db()
        ok, out = self.build(p, path)
        self.assertIn("4 rows", out)
        self.sql(path, "DELETE FROM orders WHERE id = 1")  # an old row vanishing upstream is not replayed
        self.sql(path, "UPDATE orders SET status = 'late' WHERE id = 4")
        self.sql(path, "INSERT INTO orders VALUES (5, 1, 'paid', 7)")
        ok, out = self.build(p, path)
        self.assertTrue(ok, out)
        self.assertIn("2 merged", out)
        self.assertEqual(self.sql(path, 'SELECT id, status FROM "s.Log" ORDER BY id'),
                         [(1, "paid"), (2, "paid"), (3, "void"), (4, "late"), (5, "paid")])
        ok, out = self.build(p, path, full=True)
        self.assertEqual(self.sql(path, 'SELECT count(*) FROM "s.Log"'), [(4,)])

    def test_incremental_refuses_changed_columns(self):
        p = self.project({"s.Log.asql": "BUILD AS INCREMENTAL BY id; SELECT id, status FROM orders"})
        path = self.db()
        self.build(p, path)
        with open(os.path.join(self.dir, "s.Log.asql"), "w") as fh:
            fh.write("BUILD AS INCREMENTAL BY id; SELECT id, amount FROM orders")
        ok, out = self.build(Project(self.dir), path)
        self.assertFalse(ok)
        self.assertIn("its columns changed", out)
        self.assertIn("asql build --full s.Log", out)

    def test_static_check_runs_before_anything_is_built(self):
        self.project({"a.R.asql": "SELECT nope FROM orders"})
        path = self.db()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["build", "--root", self.dir, "--db", path]), 1)
        self.assertIn("there is no column named nope", err.getvalue())
        self.assertEqual(self.sql(path, "SELECT count(*) FROM sqlite_master WHERE name = 'a.R'"), [(0,)])

    def test_environment_section(self):
        self.project(SHOP)
        with open(os.path.join(self.dir, "asql.toml"), "w") as fh:
            fh.write('db = "dev.sqlite"\n\n[env.prod]\ndb = "prod.sqlite"\nprefix = "p_"\n')
        self.assertEqual(read_config(self.dir)["db"], "dev.sqlite")
        self.assertEqual(read_config(self.dir, "prod"), {"db": "prod.sqlite", "prefix": "p_"})
        prod = os.path.join(self.dir, "prod.sqlite")
        sqlite3.connect(prod).executescript(SEED)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["build", "--root", self.dir, "--env", "prod"]), 0)
        self.assertEqual(self.sql(prod, 'SELECT * FROM "p_report.Top"'), [("An",)])
        with self.assertRaises(AsqlError):
            read_config(self.dir, "staging")

    def test_duckdb(self):
        try:
            import duckdb
        except ImportError:
            self.skipTest("duckdb is not installed")
        p = self.project(SHOP)
        path = os.path.join(self.dir, "t.duckdb")
        con = duckdb.connect(path)
        for stmt in SEED.strip().split(";"):
            if stmt.strip():
                con.execute(stmt)
        con.close()
        lines = []
        engine = Engine(path)
        self.assertTrue(Runner(p, engine, out=lines.append).run(), lines)
        self.assertEqual(engine.query('SELECT * FROM "report.Top"')[1], [("An",)])
        self.assertTrue(Runner(p, engine, out=lines.append).run(changed=True))
        self.assertIn("0 built, 4 up to date", lines[-1])


class ToolsTest(ProdCase):
    def test_format_is_stable_and_keeps_meaning(self):
        p = self.project(SHOP)
        before = self.rows(p, "shop.Revenue")
        changed = tools.format_files(p, [], check=False)
        self.assertEqual(len(changed), 4)
        p2 = Project(self.dir)
        self.assertEqual(tools.format_files(p2, [], check=True), [])
        self.assertEqual(self.rows(p2, "shop.Revenue"), before)
        text = open(os.path.join(self.dir, "shop.Orders.asql")).read()
        self.assertTrue(text.startswith("-- Clean orders.\nLET orders AS\nSELECT\n  id AS order_id,"))
        self.assertIn("EXPECT UNIQUE (order_id);\nEXPECT NOT NULL (order_id, customer_id);\nEXPECT amount >= 0;", text)

    def test_format_keeps_comments_and_function_names(self):
        out = tools.format_source("let f(a) as select a as x; -- note\nselect * from f(1) -- tail\n;")
        self.assertIn("LET f(a) AS", out)
        self.assertIn("-- note", out)
        self.assertIn("FROM f(1)", out)
        self.assertIn("tail", out)

    def test_definition(self):
        p = self.project({"a.C.asql": "CONST RATE = 2;",
                          "a.R.asql": "LET x AS SELECT 1 AS n;\nSELECT n * C.RATE FROM x;"})
        d = tools.definition(p, os.path.join(self.dir, "a.R.asql"), 2, 14)
        self.assertEqual((d["name"], d["kind"], d["line"]), ("a.C.RATE", "CONST", 1))
        d = tools.definition(p, os.path.join(self.dir, "a.R.asql"), 2, 24)
        self.assertEqual((d["name"], d["kind"], d["line"]), ("a.R.x", "LET", 1))
        self.assertIsNone(tools.definition(p, os.path.join(self.dir, "a.R.asql"), 2, 1))

    def test_docs_and_graph(self):
        p = self.project(SHOP)
        page = tools.docs_html(p, Checker(p, SCHEMA))
        for needle in ("shop.Revenue", "Clean orders.", "orders.amount", "<svg", "UNIQUE (order_id)"):
            self.assertIn(needle, page)
        graph = tools.mermaid(p)
        self.assertIn('["shop.Revenue"]', graph)
        self.assertEqual(graph.count("-->"), 3)

    def test_check_json(self):
        self.project({"a.R.asql": "SELECT\n nope\nFROM orders"})
        path = self.db()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["check", "--json", "--root", self.dir, "--db", path]), 1)
        self.assertIn('"line": 2', out.getvalue())
        self.assertIn("there is no column named nope", out.getvalue())


if __name__ == "__main__":
    unittest.main()
