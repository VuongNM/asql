import os
import sqlite3
import tempfile
import unittest

from asql import AsqlError, Engine, Project, Session, tokenize
from asql.cli import main
from asql.lexer import source

SEED = """
CREATE TABLE orders (id INTEGER, customer_id INTEGER, status TEXT, amount REAL);
CREATE TABLE customers (id INTEGER, name TEXT);
INSERT INTO orders VALUES (1, 1, 'paid', 10), (2, 1, 'paid', 30), (3, 2, 'void', 99), (4, 2, 'paid', 5);
INSERT INTO customers VALUES (1, 'An'), (2, 'Binh'), (3, 'Chi');
"""


class Case(unittest.TestCase):
    def project(self, files):
        self.dir = tempfile.mkdtemp()
        for name, text in files.items():
            full = os.path.join(self.dir, name)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as fh:
                fh.write(text)
        return Project(self.dir)

    def engine(self):
        e = Engine()
        e.script(SEED)
        return e

    def rows(self, project, model, engine=None):
        sql = project.compile(project.find(model)).sql
        return (engine or self.engine()).query(sql)[1]


class LexerTest(Case):
    def test_round_trip(self):
        src = "SELECT 'it''s; FROM x' AS a, \"q.x\" /* ; */ FROM t -- end;\nWHERE a>=1.5e3::int"
        self.assertEqual(source(tokenize(src)), src)

    def test_unclosed_string(self):
        with self.assertRaises(AsqlError) as cm:
            tokenize("SELECT 'oops")
        self.assertIn("never closed", str(cm.exception))



class NamePositionTest(Case):
    def test_only_real_table_positions_are_rewritten(self):
        p = self.project({
            "m.x.asql": "SELECT 1 AS k, '2026-01-02' AS d, 5 AS e",
            "m.w.asql": "SELECT 1 AS k", "m.q.asql": "SELECT 1 AS k", "m.g.asql": "SELECT 1 AS k",
            "m.R.asql": """
                SELECT strftime('%Y', x.d) AS y, x.e
                FROM m.x x, w JOIN q ON q.k = w.k
                WHERE x.d IS NOT x.e AND w.k IN (SELECT g.k FROM g) AND x.k NOT IN (SELECT x FROM (SELECT 2 AS x))
            """,
        })
        sql = p.compile(p.find("m.R")).sql
        self.assertIn("FROM m__x x, m__w AS w JOIN m__q AS q", sql)
        self.assertIn("FROM m__g AS g", sql)
        self.assertIn("SELECT x FROM (SELECT 2 AS x)", sql)
        self.assertEqual(self.rows(p, "m.R"), [("2026", 5)])

    def test_syntax_error_has_file_and_line(self):
        p = self.project({"m.R.asql": "LET a AS SELECT 1 AS n;\n\nLET b AS\nSELECT n FROM a\nWHERE AND n = 1;"})
        with self.assertRaises(AsqlError) as cm:
            p.check()
        self.assertIn("m.R.asql:5", str(cm.exception))
        self.assertIn("can't be read", str(cm.exception))


class LetTest(Case):
    def test_let_chain(self):
        p = self.project({"Report.asql": """
            LET paid AS SELECT * FROM orders WHERE status = 'paid';
            LET per_customer AS (
                SELECT customer_id, sum(amount) AS total FROM paid GROUP BY customer_id
            );
            SELECT * FROM per_customer ORDER BY customer_id;
        """})
        self.assertEqual(self.rows(p, "Report"), [(1, 40.0), (2, 5.0)])

    def test_let_with_its_own_with(self):
        p = self.project({"R.asql": """
            LET x AS WITH t AS (SELECT 1 AS n) SELECT n + 1 AS n FROM t;
            WITH u AS (SELECT n * 10 AS n FROM x) SELECT n FROM u;
        """})
        self.assertEqual(self.rows(p, "R"), [(20,)])

    def test_last_let_is_the_result(self):
        p = self.project({"R.asql": "LET a AS SELECT 1 AS n; LET b AS SELECT n + 1 AS n FROM a;"})
        self.assertEqual(self.rows(p, "R"), [(2,)])

    def test_set_again_reads_previous_value(self):
        p = self.project({"R.asql": """
            LET x AS SELECT 1 AS n;
            LET x AS SELECT n + 1 AS n FROM x;
            LET x AS SELECT n * 10 AS n FROM x;
            SELECT x.n FROM x;
        """})
        self.assertEqual(self.rows(p, "R"), [(20,)])

    def test_let_named_like_the_real_table(self):
        p = self.project({"R.asql": """
            LET orders AS SELECT * FROM orders WHERE status = 'paid';
            SELECT count(*), max(orders.amount) FROM orders;
        """})
        self.assertEqual(self.rows(p, "R"), [(3, 30.0)])

    def test_used_before_set(self):
        p = self.project({"R.asql": "LET a AS SELECT * FROM b; LET b AS SELECT 1 AS n; SELECT * FROM a;"})
        with self.assertRaises(AsqlError) as cm:
            p.check()
        self.assertIn("used before it is set", str(cm.exception))
        self.assertIn("R.asql:1", str(cm.exception))

    def test_nothing_after_final_query(self):
        with self.assertRaises(AsqlError):
            self.project({"R.asql": "SELECT 1; LET a AS SELECT 2;"})

    def test_text_in_strings_and_comments_is_left_alone(self):
        p = self.project({"R.asql": """
            LET orders AS SELECT 1 AS n;
            SELECT 'FROM orders' AS s, n /* FROM orders */ FROM orders;
        """})
        self.assertEqual(self.rows(p, "R"), [("FROM orders", 1)])

    def test_inner_with_name_wins(self):
        p = self.project({
            "a.Orders.asql": "SELECT 'model' AS src",
            "a.R.asql": "WITH Orders AS (SELECT 'inner' AS src) SELECT src FROM Orders",
        })
        self.assertEqual(self.rows(p, "a.R"), [("inner",)])


class HierarchyTest(Case):
    FILES = {
        "core.backend.retail.Orders.asql": """
            LET orders AS SELECT id AS order_id, customer_id, status, amount FROM orders;
            LET paid AS SELECT * FROM orders WHERE status = 'paid';
            SELECT * FROM orders;
        """,
        "core/backend/retail/Customers.asql": "SELECT id AS customer_id, name FROM customers",
        "core/backend.retail.Revenue.asql": """
            SELECT Customers.name, sum(paid.amount) AS revenue
            FROM Customers JOIN Orders.paid USING (customer_id)
            GROUP BY Customers.name ORDER BY 1
        """,
        "analytics/reports/Top.asql": """
            USE core.backend.retail;
            USE core.backend.retail.Customers AS people;
            SELECT r.name FROM retail.Revenue r JOIN people p ON p.name = r.name
            ORDER BY r.revenue DESC LIMIT 1
        """,
        "analytics/reports/Star.asql": """
            USE core.backend.retail.*;
            SELECT count(*) FROM Orders, core.backend.retail.Customers
        """,
    }

    def test_dots_and_folders_mix(self):
        p = self.project(self.FILES)
        self.assertEqual([".".join(m.path) for m in p.models()], [
            "analytics.reports.Star", "analytics.reports.Top", "core.backend.retail.Customers",
            "core.backend.retail.Orders", "core.backend.retail.Revenue"])

    def test_neighbours_and_let_inside_another_model(self):
        p = self.project(self.FILES)
        self.assertEqual(self.rows(p, "core.backend.retail.Revenue"), [("An", 40.0), ("Binh", 5.0)])

    def test_use_alias_star_and_full_path(self):
        p = self.project(self.FILES)
        self.assertEqual(self.rows(p, "analytics.reports.Top"), [("An",)])
        self.assertEqual(self.rows(p, "analytics.reports.Star"), [(12,)])

    def test_find_by_file_path(self):
        p = self.project(self.FILES)
        m = p.find(os.path.join(self.dir, "core", "backend", "retail", "Customers.asql"))
        self.assertEqual(m.path, ("core", "backend", "retail", "Customers"))

    def test_typo_is_an_error_with_a_suggestion(self):
        files = dict(self.FILES)
        files["x.Bad.asql"] = "SELECT * FROM core.backend.retail.Ordres"
        p = self.project(files)
        with self.assertRaises(AsqlError) as cm:
            p.check()
        self.assertIn("Did you mean core.backend.retail.Orders?", str(cm.exception))

    def test_cycle(self):
        p = self.project({"a.A.asql": "SELECT * FROM B", "a.B.asql": "SELECT * FROM A"})
        with self.assertRaises(AsqlError) as cm:
            p.check()
        self.assertIn("circular reference: a.A -> a.B -> a.A", str(cm.exception))

    def test_duplicate_model(self):
        with self.assertRaises(AsqlError) as cm:
            self.project({"a.B.asql": "SELECT 1", "a/B.asql": "SELECT 2"})
        self.assertIn("defined twice", str(cm.exception))

    def test_model_name_same_as_real_table(self):
        # A model never reads itself, and names are case-sensitive, so this is the real table.
        p = self.project({"shop.orders.asql": "SELECT count(*) FROM orders"})
        self.assertEqual(self.rows(p, "shop.orders"), [(4,)])


class ConstTest(Case):
    FILES = {
        "cfg.Settings.asql": "CONST OK = ('paid', 'shipped'); CONST RATE = 0.1; CONST DOUBLE = RATE * 2;",
        "shop.Tax.asql": """
            USE cfg.Settings.*;
            CONST floor = 20 + 5;
            SELECT id, amount * DOUBLE AS tax, floor(amount) AS f
            FROM orders WHERE status IN OK AND amount > floor ORDER BY id
        """,
        "shop.Dotted.asql": "SELECT cfg.Settings.RATE AS rate, 3 AS RATE",
    }

    def test_constants_local_shared_and_derived(self):
        p = self.project(self.FILES)
        sql = p.compile(p.find("shop.Tax")).sql
        self.assertIn("IN ('paid', 'shipped')", sql)
        self.assertIn("amount > (20 + 5)", sql)
        self.assertIn("floor(amount)", sql)
        self.assertEqual(self.rows(p, "shop.Tax"), [(2, 6.0, 30.0)])

    def test_full_path_and_alias_untouched(self):
        p = self.project(self.FILES)
        self.assertEqual(self.rows(p, "shop.Dotted"), [(0.1, 3)])

    def test_override(self):
        p = self.project(self.FILES)
        p.set_constant("cfg.Settings.RATE", "0.5")
        p.set_constant("floor", "1")
        self.assertEqual(self.rows(p, "shop.Tax"), [(1, 10.0, 10.0), (2, 30.0, 30.0), (4, 5.0, 5.0)])

    def test_constant_is_not_a_table(self):
        p = self.project({"a.R.asql": "CONST n = 1; SELECT * FROM n"})
        with self.assertRaises(AsqlError) as cm:
            p.check()
        self.assertIn("constant, not a table", str(cm.exception))

    def test_let_and_const_cannot_share_a_name(self):
        with self.assertRaises(AsqlError):
            self.project({"a.R.asql": "CONST n = 1; LET n AS SELECT 1;"})

    def test_constants_only_file_builds_nothing(self):
        p = self.project(self.FILES)
        self.assertEqual([".".join(st.module.path) for st in p.build_plan()], ["shop.Dotted", "shop.Tax"])


class BatchTest(Case):
    def test_each_file_becomes_a_table(self):
        p = self.project(HierarchyTest.FILES)
        db = os.path.join(self.dir, "t.sqlite")
        con = sqlite3.connect(db)
        con.executescript(SEED)
        con.close()
        self.assertEqual(main(["build", "--root", self.dir, "--db", db]), 0)
        con = sqlite3.connect(db)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"core.backend.retail.Orders", "core.backend.retail.Revenue",
                         "analytics.reports.Top"} <= tables)
        self.assertEqual(con.execute('SELECT name FROM "analytics.reports.Top"').fetchall(), [("An",)])
        con.close()
        # Run again as views with flat names: must replace, not fail.
        self.assertEqual(main(["build", "--root", self.dir, "--db", db, "--view", "--sep", "__"]), 0)
        con = sqlite3.connect(db)
        self.assertEqual(con.execute("SELECT * FROM core__backend__retail__Revenue").fetchall(),
                         [("An", 40.0), ("Binh", 5.0)])
        con.close()

    def test_inputs_are_built_first(self):
        p = self.project(HierarchyTest.FILES)
        order = [".".join(st.module.path) for st in p.build_plan()]
        self.assertLess(order.index("core.backend.retail.Customers"), order.index("core.backend.retail.Revenue"))
        self.assertLess(order.index("core.backend.retail.Revenue"), order.index("analytics.reports.Top"))
        sql = dict((".".join(st.module.path), st.sql) for st in p.build_plan())["analytics.reports.Top"]
        self.assertIn('"core.backend.retail.Revenue" r', sql)


class ShellTest(Case):
    def session(self, files=None):
        p = self.project(files or HierarchyTest.FILES)
        self.lines = []
        return Session(p, self.engine(), out=self.lines.append)

    def feed(self, s, *lines):
        buf = ""
        for line in lines:
            buf, go = s.feed(buf, line)
        return "\n".join(self.lines)

    def test_variables_and_inspection(self):
        s = self.session()
        out = self.feed(s, r"\cd core.backend.retail",
                        "LET big AS SELECT * FROM Orders", "WHERE amount > limit_;",
                        "CONST limit_ = 20;",
                        "LET big AS SELECT * FROM Orders", "WHERE amount > limit_;",
                        r"\vars", "big;", r"\d big", r"\sql big")
        self.assertIn("error: there is no column named limit_", out)  # limit_ not set yet
        self.assertIn("limit_ = 20", out)
        self.assertIn("big is set. Columns: order_id INTEGER, customer_id INTEGER, status TEXT, amount REAL", out)
        self.assertIn("LET    big     order_id INTEGER, customer_id INTEGER, status TEXT, amount REAL", out)
        self.assertIn("(2 rows)", out)
        self.assertIn("reads:   core.backend.retail.Orders, limit_", out)
        self.assertIn("amount > 20", out)
        self.assertEqual([d.name for d in s.module.decls], ["limit_", "big"])

    def test_load_model_and_look_inside(self):
        s = self.session()
        out = self.feed(s, r"\load core.backend.retail.Orders", r"\vars", "paid;", r"\ls", r"\q")
        self.assertIn("loaded 2 variables", out)
        self.assertIn("LET    paid    order_id INTEGER, customer_id INTEGER, status TEXT, amount REAL", out)
        self.assertIn("(3 rows)", out)
        self.assertIn("Revenue", out)

    def test_bad_statement_keeps_the_session_alive(self):
        s = self.session()
        out = self.feed(s, "LET a AS SELECT * FROM core.backend.retail.Nope;", "LET a AS SELECT 1 AS n;", "a;")
        self.assertIn("error: there is no model or variable named core.backend.retail.Nope", out)
        self.assertIn("(1 row)", out)


if __name__ == "__main__":
    unittest.main()
