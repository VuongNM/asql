"""Runs against a real Postgres, and only when ASQL_TEST_PG is set to an admin URL.

The tests create and drop databases on that server, so point it at one you can throw away.
"""
import os
import unittest
import uuid

from asql import AsqlError, Engine, Project
from asql.build import Runner
from asql.semantic import Checker

from test_asql import Case
from test_prod import SHOP

ADMIN = os.environ.get("ASQL_TEST_PG")

AVAILABLE = False
if ADMIN:  # never fall back to whatever server happens to be running on this machine
    try:
        import psycopg2

        psycopg2.connect(ADMIN, connect_timeout=2).close()
        AVAILABLE = True
    except Exception:
        pass

SEED = """
CREATE TABLE orders (id INTEGER, customer_id INTEGER, status TEXT, amount DOUBLE PRECISION);
CREATE TABLE customers (id INTEGER, name TEXT);
INSERT INTO orders VALUES (1, 1, 'paid', 10), (2, 1, 'paid', 30), (3, 2, 'void', 99), (4, 2, 'paid', 5);
INSERT INTO customers VALUES (1, 'An'), (2, 'Binh'), (3, 'Chi');
"""


@unittest.skipUnless(AVAILABLE, "no Postgres at ASQL_TEST_PG")
class PostgresTest(Case):
    def setUp(self):
        self.name = "asql_t_" + uuid.uuid4().hex[:10]
        admin = psycopg2.connect(ADMIN)
        admin.autocommit = True
        admin.cursor().execute("CREATE DATABASE " + self.name)
        admin.close()
        self.url = ADMIN.rsplit("/", 1)[0] + "/" + self.name
        self.e = Engine(self.url)
        self.e.script(SEED)

    def tearDown(self):
        self.e.con.close()
        admin = psycopg2.connect(ADMIN)
        admin.autocommit = True
        admin.cursor().execute("DROP DATABASE IF EXISTS %s WITH (FORCE)" % self.name)
        admin.close()

    def pg_project(self, files):
        self.project(files)
        return Project(self.dir, "postgres")

    def build(self, p, **kw):
        lines = []
        cascade = kw.pop("cascade", False)
        runner = Runner(p, self.e, out=lines.append, cascade=cascade, **{k: kw.pop(k) for k in ("sep", "layout") if k in kw})
        return runner.run(**kw), "\n".join(lines)

    def q(self, sql):
        return self.e.query(sql)[1]

    def rewrite(self, name, text):
        with open(os.path.join(self.dir, name), "w") as fh:
            fh.write(text)

    def test_namespaces_become_schemas(self):
        p = self.pg_project(SHOP)
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        self.assertEqual(self.q('SELECT * FROM report."Top"'), [("An",)])
        self.assertEqual(self.q('SELECT name, revenue FROM shop."Revenue" ORDER BY 1'), [("An", 40.0), ("Binh", 5.0)])
        self.assertEqual(self.e.relation_kind("report", "Top"), "view")
        ok, out = self.build(p, changed=True)
        self.assertIn("0 built, 4 up to date", out)

    def test_rebuild_keeps_views_and_grants(self):
        p = self.pg_project(SHOP)
        self.build(p)
        self.e.execute('CREATE VIEW mine AS SELECT count(*) AS n FROM shop."Orders"')  # not made by asql
        self.e.execute("CREATE ROLE %s_reader" % self.name)
        self.e.execute('GRANT SELECT ON shop."Orders" TO %s_reader' % self.name)
        self.e.execute("INSERT INTO orders VALUES (6, 2, 'paid', 500)")
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        self.assertEqual(self.q("SELECT n FROM mine"), [(5,)])
        self.assertEqual(self.q('SELECT * FROM report."Top"'), [("Binh",)])
        self.assertEqual(self.q("SELECT has_table_privilege('%s_reader', 'shop.\"Orders\"', 'select')" % self.name),
                         [(True,)])
        self.e.execute('DROP OWNED BY %s_reader' % self.name)
        self.e.execute("DROP ROLE %s_reader" % self.name)

    def test_changed_columns_need_cascade_when_something_depends(self):
        p = self.pg_project(SHOP)
        self.build(p)
        self.e.execute('CREATE VIEW mine AS SELECT count(*) AS n FROM shop."Customers"')
        with open(os.path.join(self.dir, "shop.Customers.asql"), "w") as fh:
            fh.write("SELECT id AS customer_id, name, 1 AS tier FROM customers")
        p = Project(self.dir, "postgres")
        ok, out = self.build(p, keep_going=True)
        self.assertFalse(ok)
        self.assertIn("--cascade", out)
        self.assertEqual(len(self.e.columns('SELECT * FROM shop."Customers"')), 2)  # untouched
        self.assertIsNone(self.e.relation_kind("shop", "Customers__new"))
        ok, out = self.build(p, cascade=True)
        self.assertTrue(ok, out)
        self.assertEqual(len(self.e.columns('SELECT * FROM shop."Customers"')), 3)
        self.assertEqual(self.q('SELECT * FROM report."Top"'), [("An",)])

    def test_failed_check_leaves_the_old_table(self):
        p = self.pg_project(SHOP)
        self.build(p)
        self.e.execute("INSERT INTO orders VALUES (5, 2, 'paid', -1)")
        ok, out = self.build(p, keep_going=True)
        self.assertFalse(ok)
        self.assertIn("EXPECT amount >= 0: 1 row breaks it", out)
        self.assertEqual(self.q('SELECT count(*) FROM shop."Orders"'), [(4,)])
        self.assertIsNone(self.e.relation_kind("shop", "Orders__new"))

    def test_incremental(self):
        p = self.pg_project({"s.Log.asql": """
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
        self.assertEqual(self.q('SELECT id, status FROM s."Log" ORDER BY id')[-2:], [(4, "late"), (5, "paid")])

    def test_flat_names_fold_to_lower_case(self):
        p = self.pg_project(SHOP)
        ok, out = self.build(p, sep="__", layout="flat")
        self.assertTrue(ok, out)
        self.assertEqual(self.q("SELECT name FROM report__top"), [("An",)])

    def test_name_too_long(self):
        p = self.pg_project({"a.%s.asql" % ("X" * 60): "SELECT 1 AS n"})
        with self.assertRaises(AsqlError) as cm:
            self.build(p)
        self.assertIn("too long a name for Postgres", str(cm.exception))

    def test_long_step_names_are_shortened(self):
        deep = "very_long_namespace_segment"
        p = self.pg_project({"%s.%s.%s.Model.asql" % (deep, deep, deep):
                             "LET a_rather_long_variable_name AS SELECT 1 AS n; SELECT * FROM a_rather_long_variable_name",
                             "x.R.asql": "SELECT n FROM %s.%s.%s.Model.a_rather_long_variable_name" % (deep, deep, deep)})
        sql = p.compile(p.find("x.R")).sql
        self.assertTrue(all(len(w) <= 63 for w in sql.replace("(", " ").split()))
        self.assertEqual(self.q(sql), [(1,)])

    def test_check_and_lineage_with_tables_in_other_schemas(self):
        self.e.script("CREATE SCHEMA raw; CREATE TABLE raw.events (id INTEGER, kind TEXT)")
        p = self.pg_project({
            "a.Good.asql": "SELECT e.id, o.amount FROM raw.events e JOIN public.orders o ON o.id = e.id",
            "a.Bad.asql": "SELECT knd FROM raw.events",
            "a.Worse.asql": "SELECT 1 AS n FROM raw.evnts",
        })
        c = Checker(p, self.e.schema(), self.e.default_schema)
        errs = "\n".join(str(e) for e in c.check_all())
        self.assertIn("there is no column named knd. Did you mean kind?", errs)
        self.assertIn("there is no table named raw.evnts. Did you mean raw.events?", errs)
        self.assertEqual(errs.count("\n"), 1)
        rows = Checker(p, self.e.schema(), self.e.default_schema).lineage(p.find("a.Good"))
        self.assertEqual([(r[0], r[2]) for r in rows], [("id", ["raw.events.id"]), ("amount", ["orders.amount"])])

    def test_password_is_not_printed(self):
        login = self.url.split("://", 1)[1].split("@", 1)[0]  # user, or user:password
        url = self.url if ":" in login else self.url.replace("://%s@" % login, "://%s:hunter2@" % login, 1)
        secret = url.split("://", 1)[1].split("@", 1)[0]  # user:password
        engine = Engine(url)
        self.assertNotIn(secret + "@", engine.label)
        lines = []
        Runner(self.pg_project({"a.R.asql": "SELECT 1 AS n"}), engine, out=lines.append).run()
        self.assertNotIn(secret + "@", "\n".join(lines))
        self.assertIn(secret.split(":")[0] + ":***@", lines[-1])
        engine.con.close()

    def test_persisted_variables_get_a_schema_named_after_the_file(self):
        import datetime
        from test_persist import DAILY, Clock

        clock = Clock("2026-11-30 12:00")
        p = Project(self.project(DAILY).root, "postgres")
        p.check()
        lines = []
        r = Runner(p, self.e, out=lines.append, clock=clock)
        self.assertTrue(r.run(), lines)
        rows = self.e.query('SELECT name, revenue FROM "jobs.Morning"."revenue_per_customer" ORDER BY 1')[1]
        self.assertEqual(rows, [("An", 40.0), ("Binh", 5.0), ("Chi", 0.0)])
        clock.set("2026-12-01 07:35")
        del lines[:]
        self.assertTrue(r.refresh(), lines)
        self.assertEqual([l.split()[0] for l in lines[:2]], ["built", "built"])
        self.assertTrue(r.refresh())
        self.assertEqual(datetime.datetime.fromisoformat(r._state()["jobs.Morning.orders"][1]).hour, 7)

    def test_a_view_that_another_view_reads_can_be_rebuilt(self):
        p = self.pg_project({"v.Base.asql": "BUILD AS VIEW;\nSELECT id, status FROM orders",
                             "v.Top.asql": "BUILD AS VIEW;\nSELECT id FROM Base WHERE status = 'paid'"})
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        ok, out = self.build(p)  # Postgres won't drop v.Base while v.Top is built on it
        self.assertTrue(ok, out)
        self.rewrite("v.Base.asql", "BUILD AS VIEW;\nSELECT id, status FROM orders WHERE id > 1")
        p = Project(self.dir, "postgres")
        ok, out = self.build(p)
        self.assertTrue(ok, out)
        self.assertEqual(self.q('SELECT count(*) FROM v."Top"'), [(2,)])

    def test_a_view_is_checked_before_it_replaces_the_old_table(self):
        p = self.pg_project({"v.A.asql": "SELECT id FROM orders;\nEXPECT id < 4"})
        ok, out = self.build(p, test=False)
        self.assertTrue(ok, out)
        self.rewrite("v.A.asql", "BUILD AS VIEW;\nSELECT id FROM orders;\nEXPECT id < 4")
        ok, out = self.build(Project(self.dir, "postgres"))
        self.assertFalse(ok)
        self.assertEqual(self.e.relation_kind("v", "A"), "table")
        self.assertIsNone(self.e.relation_kind("v", "A__new"))

    def test_a_table_asql_did_not_make_is_left_alone(self):
        self.e.execute('CREATE SCHEMA v; CREATE TABLE v."A" (precious INTEGER)')
        p = self.pg_project({"v.A.asql": "SELECT id FROM orders"})
        ok, out = self.build(p)
        self.assertFalse(ok)
        self.assertIn("asql did not make it", out)
        self.assertEqual(self.e.columns('SELECT * FROM v."A"'), ["precious"])


if __name__ == "__main__":
    unittest.main()
