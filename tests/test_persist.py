"""PERSIST (variables written as tables, with a schedule) and IMPORT."""
import datetime

from asql import AsqlError, Project
from asql import tools
from asql.build import Runner, last_runs
from asql.parser import parse_module
from asql.shell import tree

from test_asql import Case

DAILY = {
    "shop.Orders.asql": "SELECT id AS order_id, customer_id, status, amount FROM orders",
    "shop.Customers.asql": "SELECT id AS customer_id, name FROM customers",
    "jobs.Morning.asql": """
        IMPORT shop AS retail;

        LET orders AS
        SELECT order_id, customer_id, amount FROM retail.Orders WHERE status = 'paid';

        LET revenue_per_customer AS
        SELECT c.name, coalesce(sum(o.amount), 0) AS revenue
        FROM retail.Customers c LEFT JOIN orders o ON o.customer_id = c.customer_id
        GROUP BY c.name;

        persist orders daily at 07:00
        persist revenue_per_customer
        after orders
        daily at 07:30
    """,
}


def at(text):
    return datetime.datetime.fromisoformat(text)


class Clock:
    """A clock the test moves by hand."""

    def __init__(self, text):
        self.now = at(text)

    def __call__(self):
        return self.now

    def set(self, text):
        self.now = at(text)


def parse(text):
    return parse_module(text, ("a", "B"), "a.B.asql")


class PersistSyntaxTest(Case):
    def test_forms(self):
        m = parse("""
            LET orders AS SELECT 1 AS a;
            LET customers AS SELECT 1 AS a;
            LET shippings AS SELECT 1 AS a;
            LET revenue AS SELECT * FROM orders;
            PERSIST customers;
            PERSIST orders DAILY AT 07:00;
            PERSIST shippings AFTER orders DAILY;
            PERSIST revenue
              AFTER orders AND customers, core.x.Shippings
              DAILY AT 7 ON STALE CONTINUE;
        """)
        by = {p.name: p for p in m.persists}
        self.assertEqual((by["customers"].every, by["customers"].at), (None, None))
        self.assertEqual(by["orders"].when(), "daily at 07:00")
        self.assertEqual(by["shippings"].after, [("orders",)])
        self.assertEqual(by["shippings"].when(), "daily")
        self.assertEqual(by["revenue"].after, [("orders",), ("customers",), ("core", "x", "Shippings")])
        self.assertEqual((by["revenue"].at, by["revenue"].on_stale), (420, "warn"))  # CONTINUE = WARN
        for word in ("FAIL", "WARN", "IGNORE"):
            m = parse("LET a AS SELECT 1; PERSIST a DAILY ON STALE %s;" % word)
            self.assertEqual(m.persists[0].on_stale, word.lower())

    def test_semicolons_are_optional_between_persist_lines(self):
        m = parse("let orders as select 1 as a;\nlet rev as select * from orders\n"
                  "persist orders daily at 07:00\npersist rev after orders daily at 7:30pm\n")
        self.assertEqual([p.when() for p in m.persists], ["daily at 07:00", "daily at 19:30"])
        self.assertIsNone(m.query)
        self.assertNotIn("persist", m.decls[1].text)

    def test_a_column_called_persist_is_left_alone(self):
        m = parse("SELECT a,\npersist\nFROM t")
        self.assertEqual(m.persists, [])
        self.assertIsNotNone(m.query)

    def test_mistakes(self):
        for text, want in [
            ("LET a AS SELECT 1; PERSIST b;", "there is no LET b in this file (it has: a)"),
            ("LET a AS SELECT 1; PERSIST a; PERSIST a DAILY;", "persisted twice"),
            ("LET f(x) AS SELECT x; PERSIST f;", "takes arguments"),
            ("LET a AS SELECT 1; PERSIST a AT 07:00;", "AT needs DAILY"),
            ("LET a AS SELECT 1; PERSIST a DAILY AT 25:00;", "not a time of day"),
            ("LET a AS SELECT 1; PERSIST a DAILY AT soon;", "AT needs a time of day"),
            ("LET a AS SELECT 1; PERSIST a ON STALE WARN;", "only means something with a schedule"),
            ("LET a AS SELECT 1; PERSIST a DAILY ON STALE MAYBE;", "ON STALE FAIL | WARN | IGNORE"),
            ("LET a AS SELECT 1; PERSIST a AFTER DAILY;", "AFTER needs a name"),
            ("LET a AS SELECT 1; PERSIST a DAILY; LET b AS SELECT 2;", "PERSIST goes at the end"),
        ]:
            with self.assertRaises(AsqlError) as cm:
                parse(text)
            self.assertIn(want, cm.exception.message, text)

    def test_format(self):
        src = "LET a AS SELECT 1 AS x;\nLET b AS SELECT * FROM a\npersist a daily at 7\npersist b after a daily on stale ignore\n"
        out = tools.format_source(src)
        self.assertTrue(out.endswith("PERSIST a DAILY AT 07:00;\nPERSIST b AFTER a DAILY ON STALE IGNORE;\n"), out)
        self.assertEqual(tools.format_source(out), out)


class ImportTest(Case):
    FILES = {
        "core.retail.Orders.asql": "LET paid AS SELECT * FROM orders WHERE status = 'paid'; SELECT * FROM orders",
        "core.retail.Customers.asql": "SELECT id AS customer_id, name FROM customers",
    }

    def one(self, text):
        files = dict(self.FILES)
        files["report.R.asql"] = text
        p = self.project(files)
        p.check()
        return self.rows(p, "report.R")

    def test_a_file_under_a_name(self):
        self.assertEqual(self.one("IMPORT core.retail.Orders AS O; SELECT count(*) FROM O"), [(4,)])
        self.assertEqual(self.one("import core.retail.Orders; SELECT count(*) FROM Orders.paid"), [(3,)])

    def test_everything_in_a_namespace(self):
        self.assertEqual(self.one("IMPORT core.retail.*; SELECT count(*) FROM Customers"), [(3,)])

    def test_a_namespace_under_a_name(self):
        rows = self.one("""
            IMPORT core.retail AS retail_space;
            SELECT c.name, count(o.id) FROM retail_space.Customers c
            LEFT JOIN retail_space.Orders o ON o.customer_id = c.customer_id
            GROUP BY c.name ORDER BY c.name
        """)
        self.assertEqual(rows, [("An", 2), ("Binh", 2), ("Chi", 0)])

    def test_import_and_use_are_the_same(self):
        self.assertEqual(self.one("USE core.retail AS r; SELECT count(*) FROM r.Orders"), [(4,)])
        self.assertEqual(tools.format_source("import core.retail as r;\nuse a.b.*;\nselect 1"),
                         "IMPORT core.retail AS r;\nUSE a.b.*;\n\nSELECT\n  1;\n")

    def test_importing_nothing_is_an_error(self):
        with self.assertRaises(AsqlError) as cm:
            self.one("IMPORT core.retial AS r; SELECT 1 AS a")
        self.assertIn("IMPORT core.retial: nothing lives under core.retial", cm.exception.message)


class Base(Case):
    def runner(self, files=DAILY, clock=None, **kw):
        self.p = self.project(files)
        self.p.check()
        self.e = self.engine()
        self.lines = []
        return Runner(self.p, self.e, out=self.lines.append, clock=clock or datetime.datetime.now, **kw)

    def table(self, name):
        return self.e.query('SELECT * FROM "%s" ORDER BY 1' % name)[1]


class PersistBuildTest(Base):
    def test_persisted_variables_become_tables(self):
        r = self.runner()
        self.assertTrue(r.run(), self.lines)
        built = {t[0] for t in self.e.tables()}
        self.assertIn("jobs.Morning.orders", built)
        self.assertIn("jobs.Morning.revenue_per_customer", built)
        self.assertNotIn("jobs.Morning", built)  # no final query, so the file has no table of its own
        self.assertEqual(self.table("jobs.Morning.revenue_per_customer"),
                         [("An", 40.0), ("Binh", 5.0), ("Chi", 0)])

    def test_batch_reads_the_persisted_table_but_a_plain_run_inlines_it(self):
        self.runner()
        steps = {s.label: s for s in self.p.build_plan()}
        rev = steps["jobs.Morning.revenue_per_customer"]
        self.assertIn('"jobs.Morning.orders"', rev.sql)
        self.assertNotIn("WITH", rev.sql)
        self.assertEqual(rev.after, ["jobs.Morning.orders"])
        self.assertIn("WITH", self.p.compile(self.p.find("jobs.Morning")).sql)
        self.assertEqual(self.rows(self.p, "jobs.Morning"), [("An", 40.0), ("Binh", 5.0), ("Chi", 0)])

    def test_another_file_reads_a_persisted_variable(self):
        files = dict(DAILY)
        files["report.Top.asql"] = "SELECT name FROM jobs.Morning.revenue_per_customer ORDER BY revenue DESC LIMIT 1"
        r = self.runner(files)
        labels = [s.label for s in self.p.build_plan()]
        self.assertLess(labels.index("jobs.Morning.revenue_per_customer"), labels.index("report.Top"))
        self.assertTrue(r.run(), self.lines)
        self.assertEqual(self.table("report.Top"), [("An",)])

    def test_a_final_query_still_gives_the_file_its_own_table(self):
        r = self.runner({"a.B.asql": "LET x AS SELECT 1 AS n; SELECT n + 1 AS m FROM x; PERSIST x;"})
        self.assertTrue(r.run(), self.lines)
        self.assertEqual(self.table("a.B.x"), [(1,)])
        self.assertEqual(self.table("a.B"), [(2,)])

    def test_one_table_can_be_built_by_name(self):
        r = self.runner()
        self.assertTrue(r.run(targets=self.p.find_targets("jobs.Morning.orders")), self.lines)
        built = [l.split()[1] for l in self.lines if l.strip().startswith("built")]
        self.assertEqual(built, ["shop.Orders", "jobs.Morning.orders"])

    def test_ls_shows_them(self):
        self.runner()
        self.assertIn("-> table jobs.Morning.orders   daily at 07:00", tree(self.p))

    def test_project_wide_mistakes(self):
        for files, want in [
            ({"a.B.asql": "LET x AS SELECT 1 AS n; PERSIST x AFTER nope DAILY;"},
             "AFTER nope: there is no model or variable named nope"),
            ({"a.B.asql": "LET y AS SELECT 1 AS n; LET x AS SELECT 2 AS n; PERSIST x AFTER y DAILY;"},
             "y is not written as a table, so there is nothing to wait for. Add PERSIST y;"),
            ({"a.B.asql": "LET x AS SELECT 1 AS n; PERSIST x AFTER x DAILY;"}, "can't come after itself"),
            ({"a.B.asql": "LET x AS SELECT 1 AS n; PERSIST x;", "a.B.x.asql": "SELECT 1 AS n"},
             "which is also the file"),
            ({"a.B.asql": "LET x AS SELECT 1 AS n; EXPECT ROWS >= 1; PERSIST x;"},
             "this file only persists variables"),
            ({"a.B.asql": "LET x AS SELECT 1 AS n; LET y AS SELECT * FROM x; "
                          "PERSIST x DAILY AT 08:00; PERSIST y DAILY AT 07:30;"},
             "y is refreshed at 07:30, but it reads a.B.x, which is refreshed later, at 08:00"),
            ({"a.B.asql": "LET x AS SELECT 1 AS n; LET y AS SELECT 2 AS n; "
                          "PERSIST x AFTER y DAILY; PERSIST y AFTER x DAILY;"}, "circular reference"),
        ]:
            with self.assertRaises(AsqlError) as cm:
                self.project(files).check()
            self.assertIn(want, cm.exception.message)


class RefreshTest(Base):
    def states(self):
        return [l.split()[0] for l in self.lines if l.startswith("  ")]

    def refresh(self, r, moment, **kw):
        self.clock.set(moment)
        del self.lines[:]
        return r.refresh(**kw)

    def start(self, files=DAILY):
        self.clock = Clock("2026-11-30 12:00")
        r = self.runner(files, clock=self.clock)
        self.assertTrue(r.run(), self.lines)
        return r

    def test_each_table_is_written_when_its_time_comes(self):
        r = self.start()
        self.assertTrue(self.refresh(r, "2026-12-01 06:50"))
        self.assertEqual(self.states(), ["fresh", "fresh"])
        self.assertTrue(self.refresh(r, "2026-12-01 07:05"))
        self.assertEqual(self.states(), ["built", "fresh"])
        self.assertTrue(self.refresh(r, "2026-12-01 07:35"))
        self.assertEqual(self.states(), ["fresh", "built"])
        self.assertTrue(self.refresh(r, "2026-12-01 07:40"))
        self.assertEqual(self.states(), ["fresh", "fresh"])

    def test_a_missed_run_is_caught_up(self):
        r = self.start()
        self.assertTrue(self.refresh(r, "2026-12-03 03:00"))  # nothing ran on 1 and 2 December
        self.assertEqual(self.states(), ["built", "built"])

    def test_a_stale_input_stops_the_table_and_keeps_the_old_rows(self):
        r = self.start()
        self.e.execute('ALTER TABLE "shop.Orders" RENAME TO hidden')
        self.assertFalse(self.refresh(r, "2026-12-01 07:35"))
        self.assertEqual(self.states(), ["FAILED", "STALE"])
        self.assertIn("jobs.Morning.orders (last written 2026-11-30 12:00) was not refreshed on 2026-12-01",
                      self.lines[1])
        self.assertEqual(len(self.table("jobs.Morning.revenue_per_customer")), 3)
        self.assertEqual([row[2] for row in last_runs(self.e)], ["failed", "stale"])
        self.e.execute('ALTER TABLE hidden RENAME TO "shop.Orders"')
        self.assertTrue(self.refresh(r, "2026-12-01 08:10"))
        self.assertEqual(self.states(), ["built", "built"])

    def stale(self, policy):
        """Orders can't be refreshed; revenue_per_customer is due with `policy`."""
        files = dict(DAILY)
        files["jobs.Morning.asql"] = files["jobs.Morning.asql"].replace(
            "daily at 07:30", "daily at 07:30 " + policy)
        r = self.start(files)
        self.e.execute('ALTER TABLE "shop.Orders" RENAME TO hidden')
        self.e.execute('DELETE FROM "jobs.Morning.revenue_per_customer"')
        self.assertFalse(self.refresh(r, "2026-12-01 07:35"))  # orders itself failed
        return r

    def test_on_stale_fail_forces_a_failure_even_when_the_project_says_otherwise(self):
        r = self.stale("on stale fail")
        self.assertEqual(self.states(), ["FAILED", "STALE"])
        self.assertFalse(self.refresh(r, "2026-12-01 07:36", on_stale="ignore"))
        self.assertEqual(self.states(), ["FAILED", "STALE"])
        self.assertEqual(self.table("jobs.Morning.revenue_per_customer"), [])

    def test_on_stale_warn_writes_it_anyway_with_a_warning(self):
        self.stale("on stale warn")
        self.assertEqual(self.states(), ["FAILED", "WARNING", "built"])
        self.assertIn("jobs.Morning.orders (last written 2026-11-30 12:00) was not refreshed on 2026-12-01. "
                      "Written anyway (ON STALE WARN).", self.lines[1])
        self.assertIn("1 from an old input", self.lines[-2])
        self.assertIn("old input: jobs.Morning.orders", last_runs(self.e)[1][6])
        self.assertEqual(len(self.table("jobs.Morning.revenue_per_customer")), 3)

    def test_on_stale_ignore_writes_it_and_says_nothing(self):
        self.stale("on stale ignore")
        self.assertEqual(self.states(), ["FAILED", "built"])
        self.assertNotIn("old", self.lines[1])
        self.assertEqual(last_runs(self.e)[1][6], "")
        self.assertEqual(len(self.table("jobs.Morning.revenue_per_customer")), 3)

    def test_warn_alone_does_not_fail_the_refresh(self):
        files = dict(DAILY)
        files["jobs.Morning.asql"] = files["jobs.Morning.asql"].replace(
            "persist orders daily at 07:00", "persist orders after retail.Orders daily at 07:00 on stale warn")
        r = self.start(files)
        self.assertTrue(self.refresh(r, "2026-12-01 07:35"))
        self.assertEqual(self.states(), ["WARNING", "built", "built"])

    def test_the_project_default_can_be_warn_or_ignore(self):
        r = self.start()
        self.e.execute('ALTER TABLE "shop.Orders" RENAME TO hidden')
        self.refresh(r, "2026-12-01 07:35", on_stale="warn")
        self.assertEqual(self.states(), ["FAILED", "WARNING", "built"])
        self.refresh(r, "2026-12-02 07:35", on_stale="ignore")
        self.assertEqual(self.states(), ["FAILED", "built"])

    def test_a_scheduled_table_it_reads_counts_even_without_after(self):
        files = dict(DAILY)
        files["jobs.Morning.asql"] = files["jobs.Morning.asql"].replace("after orders\n", "\n")
        r = self.start(files)
        self.e.execute('ALTER TABLE "shop.Orders" RENAME TO hidden')
        self.assertFalse(self.refresh(r, "2026-12-01 07:35"))
        self.assertEqual(self.states(), ["FAILED", "STALE"])

    def test_after_without_a_time_runs_as_soon_as_its_inputs_are_newer(self):
        files = dict(DAILY)
        files["jobs.Morning.asql"] = files["jobs.Morning.asql"].replace("daily at 07:30", "daily")
        r = self.start(files)
        self.assertTrue(self.refresh(r, "2026-12-01 06:00"))
        self.assertEqual(self.states(), ["fresh", "waiting"])
        self.assertIn("for jobs.Morning.orders (last written 2026-11-30 12:00)", self.lines[1])
        self.assertTrue(self.refresh(r, "2026-12-01 07:01"))
        self.assertEqual(self.states(), ["built", "built"])  # same refresh, right after orders
        self.assertTrue(self.refresh(r, "2026-12-01 07:06"))
        self.assertEqual(self.states(), ["fresh", "fresh"])

    def test_after_a_file_that_has_no_schedule(self):
        files = dict(DAILY)
        files["jobs.Morning.asql"] = files["jobs.Morning.asql"].replace(
            "persist orders daily at 07:00", "persist orders after retail.Orders daily at 07:00")
        r = self.start(files)
        self.assertFalse(self.refresh(r, "2026-12-01 07:05"))
        self.assertIn("shop.Orders (last written 2026-11-30 12:00) was not refreshed on 2026-12-01", self.lines[0])
        self.clock.set("2026-12-01 07:10")
        self.assertTrue(r.run(targets=self.p.find_targets("shop.Orders")))
        self.assertTrue(self.refresh(r, "2026-12-01 07:15"))
        self.assertEqual(self.states()[0], "built")

    def test_plain_daily_is_written_once_a_day(self):
        r = self.start({"a.B.asql": "LET x AS SELECT 1 AS n; PERSIST x DAILY;"})
        self.assertTrue(self.refresh(r, "2026-11-30 23:00"))
        self.assertEqual(self.states(), ["fresh"])
        self.assertTrue(self.refresh(r, "2026-12-01 00:05"))
        self.assertEqual(self.states(), ["built"])

    def test_dry_run_and_a_pretend_moment_change_nothing_they_should_not(self):
        r = self.start()
        self.clock.set("2026-11-30 12:01")
        del self.lines[:]
        self.assertTrue(r.refresh(at("2026-12-01 07:35"), dry_run=True))
        self.assertEqual(self.states(), ["due", "due"])
        self.assertEqual(last_runs(self.e)[0][5][:10], "2026-11-30")  # nothing new was logged
        self.assertEqual(self.clock(), at("2026-11-30 12:01"))
        self.assertTrue(self.refresh(r, "2026-11-30 12:02"))
        self.assertEqual(self.states(), ["fresh", "fresh"])

    def test_build_ignores_the_schedule(self):
        r = self.start()
        self.clock.set("2026-11-30 12:30")
        del self.lines[:]
        self.assertTrue(r.run())
        self.assertEqual(self.states().count("built"), 4)

    def test_nothing_scheduled(self):
        r = self.start({"a.B.asql": "LET x AS SELECT 1 AS n; PERSIST x;"})
        self.assertTrue(self.refresh(r, "2026-12-01 07:00"))
        self.assertIn("Nothing is scheduled", self.lines[0])
