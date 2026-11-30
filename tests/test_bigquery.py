"""BigQuery.

By default these run against a stand-in (fake_bigquery.py), so they need no account.
To run them against the real thing, name a Google Cloud project you are signed in to:

    ASQL_TEST_BQ=my-project python -m pytest tests/test_bigquery.py

That creates datasets named asql_t_... in the project and deletes them afterwards.
ASQL_TEST_BQ_LOCATION picks where (default: BigQuery's own default).
"""
import contextlib
import io
import os
import tempfile
import unittest
import uuid

from asql import AsqlError, Engine, Project, Session
from asql.build import Runner, last_runs
from asql.cli import main
from asql.engine import bigquery_target, kind_of
from asql.semantic import Checker

from test_asql import Case
from test_persist import DAILY, Clock
from test_prod import SHOP

REAL = os.environ.get("ASQL_TEST_BQ")
WHERE = os.environ.get("ASQL_TEST_BQ_LOCATION")

try:
    import duckdb  # noqa: F401  (the stand-in runs on it)
    from google.cloud import bigquery  # noqa: F401

    from fake_bigquery import FakeBigQuery

    AVAILABLE, WHY = True, ""
except ImportError as e:  # say which import failed: a half-installed library looks the same as none
    AVAILABLE, WHY = False, "needs google-cloud-bigquery and duckdb (%s)" % str(e).split("\n")[0][:120]

SEED = """
CREATE TABLE orders (id INT64, customer_id INT64, status STRING, amount FLOAT64);
CREATE TABLE customers (id INT64, name STRING);
INSERT INTO orders VALUES (1, 1, 'paid', 10), (2, 1, 'paid', 30), (3, 2, 'void', 99), (4, 2, 'paid', 5);
INSERT INTO customers VALUES (1, 'An'), (2, 'Binh'), (3, 'Chi');
"""


class NamesTest(unittest.TestCase):
    """Nothing here talks to BigQuery."""

    def test_the_db_setting(self):
        self.assertEqual(kind_of("bigquery://my-project/shop"), "bigquery")
        self.assertEqual(bigquery_target("bigquery://my-project/shop?location=EU"),
                         ("my-project", "shop", {"location": "EU"}))
        self.assertEqual(bigquery_target("bigquery:///shop")[:2], ("", "shop"))
        for bad, why in (("bigquery://my-project", "bigquery://project/dataset"),
                         ("bigquery://p/my-data", "only letters, digits and _"),
                         ("bigquery://p/d?region=EU", "unknown BigQuery option 'region'")):
            with self.assertRaises(AsqlError) as cm:
                bigquery_target(bad)
            self.assertIn(why, str(cm.exception))


class DryRunTest(Case):
    def test_build_dry_run_prints_bigquery_names_without_connecting(self):
        self.project(SHOP)
        with open(os.path.join(self.dir, "asql.toml"), "w") as fh:
            fh.write('db = "bigquery://some-project/shop"\n')
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["build", "--root", self.dir, "--dry-run"]), 0)
        text = out.getvalue()
        self.assertIn("CREATE TABLE `shop__Orders` AS", text)
        self.assertIn("FROM `shop__Revenue`", text)
        self.assertNotIn('"', text)
        with open(os.path.join(self.dir, "asql.toml"), "a") as fh:
            fh.write('layout = "schema"\nsep = "_"\nprefix = "prod_"\n')
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main(["build", "--root", self.dir, "--dry-run"])
        self.assertIn("CREATE VIEW `prod_report`.`Top` AS", out.getvalue())


@unittest.skipUnless(AVAILABLE, WHY)
class BigQueryTest(Case):
    def setUp(self):
        self.name = "asql_t_" + uuid.uuid4().hex[:10]
        if REAL:
            self.client = None
            url = "bigquery://%s/%s%s" % (REAL, self.name, "?location=" + WHERE if WHERE else "")
        else:
            self.client = FakeBigQuery()
            url = "bigquery://proj/" + self.name
        self.e = Engine(url, client=self.client)
        self.addCleanup(self.drop_datasets)     # runs even when the lines below fail
        self.e.create_schema(self.name)
        self.e.script(SEED)

    def drop_datasets(self):
        if REAL:
            for d in list(self.e.con.list_datasets()):
                if d.dataset_id.startswith(self.name):
                    self.e.con.delete_dataset(d.reference, delete_contents=True, not_found_ok=True)

    def bq_project(self, files, dialect="bigquery"):
        self.dir = tempfile.mkdtemp()
        for name, text in files.items():
            with open(os.path.join(self.dir, name), "w") as fh:
                fh.write(text)
        return Project(self.dir, dialect)

    def rewrite(self, name, text, dialect="bigquery"):
        with open(os.path.join(self.dir, name), "w") as fh:
            fh.write(text)
        return Project(self.dir, dialect)

    def build(self, p, **kw):
        lines = []
        runner = Runner(p, self.e, out=lines.append, **{k: kw.pop(k) for k in ("sep", "layout", "prefix") if k in kw})
        return runner.run(**kw), "\n".join(lines)

    def q(self, sql):
        return self.e.query(sql)[1]

    # ------------------------------------------------------------- building

    def test_everything_goes_into_one_dataset(self):
        p = self.bq_project(SHOP)
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        self.assertEqual(self.q("SELECT * FROM report__Top"), [("An",)])
        self.assertEqual(self.q("SELECT name, revenue FROM shop__Revenue ORDER BY 1"), [("An", 40.0), ("Binh", 5.0)])
        self.assertEqual(self.e.relation_kind("", "report__Top"), "view")
        self.assertEqual(self.e.relation_kind("", "shop__Orders"), "table")
        self.assertIsNone(self.e.relation_kind("", "shop__Orders__new"))
        ok, out = self.build(p, changed=True)
        self.assertIn("0 built, 4 up to date", out)

    def test_namespaces_become_datasets(self):
        p = self.bq_project(SHOP)
        prefix = self.name + "_"
        ok, out = self.build(p, layout="schema", prefix=prefix)
        self.assertTrue(ok, out)
        self.assertEqual(self.q("SELECT * FROM `%sreport`.`Top`" % prefix), [("An",)])
        self.assertEqual(self.e.relation_kind(prefix + "shop", "Orders"), "table")
        self.assertEqual(self.e.relation_kind(prefix + "report", "Top"), "view")
        self.assertIn((prefix + "shop.Revenue", "table"), self.e.tables())

    def test_a_dataset_name_must_be_plain(self):
        p = self.bq_project(SHOP)
        with self.assertRaises(AsqlError) as cm:
            self.build(p, layout="schema", prefix="my-")
        self.assertIn("can't be a BigQuery dataset", str(cm.exception))

    def test_failed_check_leaves_the_old_table(self):
        p = self.bq_project(SHOP)
        self.build(p)
        self.e.execute("INSERT INTO orders VALUES (5, 2, 'paid', -1)")
        ok, out = self.build(p, keep_going=True)
        self.assertFalse(ok)
        self.assertIn("EXPECT amount >= 0: 1 row breaks it", out)
        self.assertEqual(self.q("SELECT count(*) FROM shop__Orders"), [(4,)])
        self.assertIsNone(self.e.relation_kind("", "shop__Orders__new"))

    def test_incremental(self):
        p = self.bq_project({"s.Log.asql": """
            BUILD AS INCREMENTAL BY id KEY id;
            SELECT id, status FROM orders;
            EXPECT UNIQUE (id);
        """})
        self.build(p)
        self.e.execute("UPDATE orders SET status = 'late' WHERE id = 4")
        self.e.execute("INSERT INTO orders VALUES (5, 1, 'paid', 7)")
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        self.assertIn("2 merged", out)
        self.assertEqual(self.q("SELECT id, status FROM s__Log ORDER BY id")[-2:], [(4, "late"), (5, "paid")])
        self.assertEqual(self.q("SELECT count(*) FROM s__Log"), [(5,)])
        for left in ("s__Log__new", "s__Log__stage"):
            self.assertIsNone(self.e.relation_kind("", left))

    def test_incremental_without_a_key_adds_only_what_is_newer(self):
        p = self.bq_project({"s.Log.asql": "BUILD AS INCREMENTAL BY id; SELECT id, status FROM orders"})
        self.build(p)
        ok, out = self.build(p)
        self.assertIn("+0 new", out)
        self.e.execute("INSERT INTO orders VALUES (5, 1, 'paid', 7)")
        ok, out = self.build(p)
        self.assertIn("+1 new", out)
        self.assertEqual(self.q("SELECT count(*) FROM s__Log"), [(5,)])

    def test_incremental_check_that_fails_keeps_the_old_rows(self):
        p = self.bq_project({"s.Log.asql": """
            BUILD AS INCREMENTAL BY id;
            SELECT id, amount FROM orders;
            EXPECT amount >= 0;
        """})
        self.build(p)
        self.e.execute("INSERT INTO orders VALUES (5, 1, 'paid', -7)")
        ok, out = self.build(p)
        self.assertFalse(ok)
        self.assertEqual(self.q("SELECT count(*) FROM s__Log"), [(4,)])

    def test_a_table_can_become_a_view_and_back(self):
        p = self.bq_project({"a.T.asql": "SELECT id FROM orders"})
        self.assertTrue(self.build(p)[0])
        self.assertEqual(self.e.relation_kind("", "a__T"), "table")
        p = self.rewrite("a.T.asql", "BUILD AS VIEW; SELECT id FROM orders WHERE id > 1")
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        self.assertEqual(self.e.relation_kind("", "a__T"), "view")
        self.assertEqual(self.q("SELECT count(*) FROM a__T"), [(3,)])
        p = self.rewrite("a.T.asql", "SELECT id FROM orders")
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        self.assertEqual(self.e.relation_kind("", "a__T"), "table")
        self.assertEqual(self.q("SELECT count(*) FROM a__T"), [(4,)])

    def test_a_failed_table_is_logged_and_the_rest_wait(self):
        p = self.bq_project({"a.Bad.asql": "SELECT * FROM no_such_table",
                             "a.Next.asql": "SELECT * FROM Bad"})
        ok, out = self.build(p)
        self.assertFalse(ok)
        self.assertIn("FAILED   a.Bad", out)
        self.assertIn("skipped  a.Next", out)
        log = {r[1]: (r[2], r[6]) for r in last_runs(self.e)}
        self.assertEqual(log["a.Bad"][0], "failed")
        self.assertIn("no_such_table", log["a.Bad"][1])

    # ------------------------------------------------------------- language

    def test_bigquery_text_in_a_file(self):
        p = self.bq_project({"a.T.asql": """
            # a note; with a ; in it, and an apostrophe: don't
            CONST greeting = 'it\\'s';
            SELECT greeting AS a, "x;y" AS b, id FROM orders WHERE status = "paid" AND id < 2
        """})
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        self.assertEqual(self.q("SELECT a, b, id FROM a__T"), [("it's", "x;y", 1)])

    def test_text_is_escaped_the_bigquery_way(self):
        text = "it's a \\ and a \"quote\"\nsecond line"
        self.assertEqual(self.q("SELECT %s AS v" % self.e.lit(text)), [(text,)])

    def test_files_written_for_another_database(self):
        p = self.bq_project(SHOP, dialect="duckdb")
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        self.assertEqual(self.q("SELECT * FROM report__Top"), [("An",)])

    def test_session(self):
        p = self.bq_project(SHOP)
        lines = []
        s = Session(p, self.e, out=lines.append)
        s.run("LET big AS SELECT * FROM shop.Orders WHERE amount > 9; SELECT count(*) AS n FROM big;")
        self.assertIn("\n 3\n", "\n".join(lines))  # 10, 30 and 99

    def test_check_and_lineage_with_tables_in_other_datasets(self):
        raw = self.name + "_raw"
        self.e.create_schema(raw)
        self.e.execute("CREATE TABLE `%s`.events (id INT64, kind STRING)" % raw)
        p = self.bq_project({
            "a.Good.asql": "SELECT e.id, o.amount FROM %s.events e JOIN orders o ON o.id = e.id" % raw,
            "a.Bad.asql": "SELECT knd FROM %s.events" % raw,
            "a.Worse.asql": "SELECT 1 AS n FROM %s.evnts" % raw,
        })
        errs = "\n".join(str(e) for e in Checker(p, self.e.schema(), self.e.default_schema).check_all())
        self.assertIn("there is no column named knd. Did you mean kind?", errs)
        self.assertIn("there is no table named %s.evnts. Did you mean %s.events?" % (raw, raw), errs)
        self.assertEqual(errs.count("\n"), 1)
        rows = Checker(p, self.e.schema(), self.e.default_schema).lineage(p.find("a.Good"))
        self.assertEqual([(r[0], r[2]) for r in rows], [("id", [raw + ".events.id"]), ("amount", ["orders.amount"])])

    # ------------------------------------------------------------ schedules

    def test_persisted_variables_and_refresh(self):
        clock = Clock("2026-11-30 12:00")
        p = self.bq_project(DAILY)
        p.check()
        lines = []
        r = Runner(p, self.e, out=lines.append, clock=clock)
        self.assertTrue(r.run(), lines)
        rows = self.q("SELECT name, revenue FROM jobs__Morning__revenue_per_customer ORDER BY 1")
        self.assertEqual(rows, [("An", 40.0), ("Binh", 5.0), ("Chi", 0.0)])
        clock.set("2026-12-01 07:35")
        del lines[:]
        self.assertTrue(r.refresh(), lines)
        self.assertEqual([l.split()[0] for l in lines[:2]], ["built", "built"])
        del lines[:]
        self.assertTrue(r.refresh())
        self.assertEqual([l.split()[0] for l in lines[:2]], ["fresh", "fresh"])


@unittest.skipUnless(AVAILABLE and not REAL, "only with the stand-in")
class StatementsTest(BigQueryTest):
    """What exactly gets sent. Only the stand-in keeps a list."""

    def test_no_transactions_and_one_job_for_the_bookkeeping(self):
        p = self.bq_project(SHOP)
        del self.client.jobs[:]
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        jobs = self.client.jobs
        self.assertFalse([j for j in jobs if j.strip().upper().startswith(("BEGIN", "COMMIT", "ROLLBACK"))])
        self.assertFalse([j for j in jobs if "TEMP TABLE" in j.upper()])
        swaps = [j for j in jobs if " COPY " in j]
        self.assertEqual(len(swaps), 3)  # three tables; the fourth is a view
        self.assertTrue(all(j.startswith("CREATE OR REPLACE TABLE") for j in swaps))
        notes = [j for j in jobs if "_asql_state" in j and "DELETE" in j]
        self.assertEqual(len(notes), 4)
        self.assertTrue(all("INSERT INTO _asql_runs" in j for j in notes))

    def test_a_view_names_the_dataset_of_every_table(self):
        p = self.bq_project(SHOP)
        self.build(p)
        view = [j for j in self.client.jobs if j.startswith("CREATE OR REPLACE VIEW")][0]
        self.assertIn("%s.`shop__Revenue`" % self.name, view.replace("`%s`" % self.name, self.name))

    def test_columns_come_from_a_dry_run(self):
        before = len(self.client.jobs)
        self.assertEqual(self.e.columns("SELECT id, amount * 2 AS twice FROM orders"), ["id", "twice"])
        self.assertEqual(len(self.client.jobs), before)
        self.assertEqual(len(self.client.dry_runs), 1)

    # The inherited tests already ran in BigQueryTest.
    for _name in [n for n in dir(BigQueryTest) if n.startswith("test_")]:
        locals()[_name] = None
    del _name


if __name__ == "__main__":
    unittest.main()
