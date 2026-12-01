"""Bugs found in review before the first public release. Each test is the smallest case that showed one."""
import contextlib
import datetime
import io
import os
import sqlite3
import tempfile
import unittest

from asql.cli import main
from asql.engine import mask
from asql.lexer import tokenize

SEED = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, country TEXT);
CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, status TEXT, amount_cents INTEGER, created_at TEXT);
INSERT INTO customers VALUES (1,'An','VN'),(2,'Binh','VN'),(3,'Chloe','FR');
INSERT INTO orders VALUES (1,1,'paid',120000,'2026-10-02'),(2,1,'paid',45000,'2026-10-19'),
  (3,2,'refunded',300000,'2026-10-21'),(4,3,'cancelled',NULL,'2026-11-01');
"""


class Case(unittest.TestCase):
    toml = 'db = "db.sqlite"\n'
    seed = SEED

    def project(self, files, toml=None, seed=None):
        self.root = tempfile.mkdtemp()
        with open(os.path.join(self.root, "asql.toml"), "w") as fh:
            fh.write(self.toml if toml is None else toml)
        self.sql(self.seed if seed is None else seed)
        for name, text in files.items():
            self.write(name, text)
        return self.root

    def write(self, name, text, encoding="utf-8"):
        path = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(text.encode(encoding))

    def sql(self, statement, db="db.sqlite"):
        con = sqlite3.connect(os.path.join(self.root, db))
        try:
            if statement.lstrip().lower().startswith("select"):
                return con.execute(statement).fetchall()
            con.executescript(statement)
            con.commit()
        finally:
            con.close()

    def asql(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(list(args) + ["--root", self.root])
        text = out.getvalue()
        self.assertNotIn("Traceback", text)
        self.assertNotIn("asql hit a bug", text)
        return code or 0, text


class NamesTest(Case):
    def test_a_cte_only_hides_a_let_where_the_cte_is_in_scope(self):
        self.project({"A.asql": """
            LET orders AS SELECT id FROM orders WHERE status = 'paid';
            SELECT (SELECT count(*) FROM orders) AS from_let,
                   (WITH orders AS (SELECT 1 AS id) SELECT count(*) FROM orders) AS from_cte;"""})
        code, out = self.asql("run", "A")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"\n\s+2 \|\s+1\n")

    def test_a_step_never_takes_the_name_of_a_cte_in_the_final_query(self):
        self.project({"A.asql": "LET base AS SELECT 1 AS x; LET derived AS SELECT * FROM base; "
                                "WITH base AS (SELECT 2 AS x) SELECT derived.x AS a, base.x AS b FROM derived, base;"})
        code, out = self.asql("run", "A")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"1 \| 2")

    def test_a_cte_named_like_a_real_table_that_a_let_reads_is_refused(self):
        self.project({"A.asql": """
            LET orders AS SELECT id, status FROM orders WHERE status = 'paid';
            WITH orders AS (SELECT * FROM orders WHERE id > 1) SELECT count(*) AS n FROM orders;"""})
        code, out = self.asql("compile", "A")
        self.assertEqual(code, 1)
        self.assertIn("Give the step another name", out)

    def test_a_quoted_name_is_the_real_table_even_next_to_a_let_of_that_name(self):
        self.project({"A.asql": """
            LET orders AS SELECT id FROM customers;
            SELECT (SELECT count(*) FROM orders) AS from_let, (SELECT count(*) FROM "orders") AS real_one;"""})
        code, out = self.asql("run", "A")
        self.assertRegex(out, r"3 \|\s+4")

    def test_reserved_words_work_as_file_and_let_names(self):
        self.project({"shop/Order.asql": "SELECT id, status FROM orders;",
                      "shop/Report.asql": "SELECT * FROM shop.Order WHERE status = 'paid';",
                      "L.asql": "LET order AS SELECT 1 AS x; SELECT * FROM order;"})
        self.assertEqual(self.asql("check")[0], 0)
        code, out = self.asql("build")
        self.assertEqual(code, 0, out)
        self.assertIn("(2 rows)", self.asql("run", "shop.Report")[1])

    def test_a_folder_called_build_is_a_namespace_like_any_other(self):
        self.project({"core/build/Orders.asql": "SELECT id FROM orders;",
                      "ok/Y.asql": "SELECT * FROM core.build.Orders;"})
        self.assertIn("(4 rows)", self.asql("run", "ok.Y")[1])

    def test_a_column_written_with_the_full_path_of_its_table(self):
        self.project({"core/retail/Orders.asql": "SELECT id AS order_id, status FROM orders;",
                      "rep/R.asql": "SELECT core.retail.Orders.order_id FROM core.retail.Orders;"})
        self.assertIn("(4 rows)", self.asql("run", "rep.R")[1])

    def test_two_files_whose_names_differ_only_in_case(self):
        self.project({"a/Orders.asql": "SELECT 1 AS x;", "a.orders.asql": "SELECT 2 AS x;",
                      "P.asql": "LET p AS SELECT 1 AS x; PERSIST p;"})
        code, out = self.asql("check")
        self.assertEqual(code, 1)
        self.assertIn("stored as the same table", out)


class TextTest(Case):
    def test_a_text_value_that_runs_over_lines_is_not_reindented(self):
        self.project({"A.asql": "LET a AS\n  SELECT 'first line\nsecond line' AS note;\nSELECT length(note) AS n FROM a;",
                      "B.asql": "SELECT length('line1\n        line2') AS n;"})
        self.assertRegex(self.asql("run", "A")[1], r"\n\s+22\n")
        self.assertRegex(self.asql("run", "B")[1], r"\n\s+19\n")

    def test_dollar_quoted_and_escaped_text_on_postgres(self):
        kinds = lambda src, d: [t.text for t in tokenize(src, dialect=d) if t.kind == "string"]
        self.assertEqual(kinds("SELECT $$it's; here$$ AS s", "postgres"), ["$$it's; here$$"])
        self.assertEqual(kinds("SELECT $tag$a ; b$tag$ AS s", "postgres"), ["$tag$a ; b$tag$"])
        self.assertEqual(kinds("SELECT E'it\\'s' AS s", "postgres"), ["E'it\\'s'"])
        self.assertEqual(kinds("SELECT $$x$$ y", "duckdb"), ["$$x$$"])
        self.assertEqual(kinds("SELECT $1 FROM t", "postgres"), [])

    def test_a_file_saved_with_a_byte_order_mark(self):
        self.project({"A.asql": "﻿SELECT 1 AS a;"})
        self.assertEqual(self.asql("run", "A")[0], 0)

    def test_a_file_that_is_not_utf8_is_named(self):
        self.project({})
        self.write("B.asql", "SELECT 'café' AS a;", "latin-1")
        code, out = self.asql("check")
        self.assertEqual(code, 1)
        self.assertIn("B.asql: this file is not UTF-8", out)


class ConstantsTest(Case):
    def test_a_constant_that_is_also_a_column_here_is_an_error_not_a_silent_swap(self):
        self.project({"A.asql": "CONST STATUS = 'paid';\nSELECT id, status FROM orders WHERE status = STATUS;"})
        code, out = self.asql("check")
        self.assertEqual(code, 1)
        self.assertIn("status is a column of orders and also the constant A.STATUS", out)
        self.assertIn("1 problem in 1 model", out)

    def test_set_quotes_a_value_for_a_constant_that_holds_text(self):
        self.project({"A.asql": "CONST SINCE = '2026-10-15';\nSELECT id FROM orders WHERE created_at >= SINCE;"})
        self.assertIn("created_at >= '2026-10-20'", self.asql("compile", "A", "--set", "SINCE=2026-10-20")[1])

    def test_set_refuses_a_name_that_is_no_constant_and_an_empty_value(self):
        self.project({"A.asql": "CONST N INTEGER = 1;\nSELECT id FROM orders WHERE id >= N;"})
        code, out = self.asql("compile", "A", "--set", "M=5")
        self.assertEqual(code, 1)
        self.assertIn("there is no constant named M", out)
        code, out = self.asql("compile", "A", "--set", "N=")
        self.assertEqual(code, 1)
        self.assertIn("needs a value", out)

    def test_a_let_given_where_a_file_is_wanted(self):
        self.project({"A.asql": "LET paid AS SELECT id FROM orders;\nSELECT * FROM paid;"})
        code, out = self.asql("compile", "A.paid")
        self.assertEqual(code, 1)
        self.assertIn("A.paid is a LET inside A", out)
        self.assertNotIn("Did you mean", out)

    def test_set_suggests_the_constant_as_it_is_written(self):
        self.project({"A.asql": "CONST SINCE = '2026-10-15';\nSELECT id FROM orders WHERE created_at >= SINCE;"})
        self.assertIn("Did you mean SINCE?", self.asql("compile", "A", "--set", "SINSE=2026-10-20")[1])

    def test_a_constant_used_above_the_line_that_sets_it(self):
        self.project({"A.asql": "CONST A = B + 1;\nCONST B = 2;\nSELECT A AS a;"})
        code, out = self.asql("check")
        self.assertEqual(code, 1)
        self.assertIn("'B' is used before it is set", out)

    def test_circular_constants(self):
        self.project({"X.asql": "CONST A = Y.B; LET f(n) AS SELECT n AS v; SELECT * FROM f(A);",
                      "Y.asql": "CONST B = X.A;"})
        code, out = self.asql("compile", "X")
        self.assertEqual(code, 1)
        self.assertIn("circular reference", out)


class FunctionsTest(Case):
    def test_a_let_that_calls_itself_is_refused_instead_of_running_forever(self):
        self.project({"A.asql": "LET f(n) AS SELECT * FROM A.f(n + 1);\nSELECT 1 AS x;"})
        code, out = self.asql("check")
        self.assertEqual(code, 1)
        self.assertIn("calls itself", out)

    def test_two_lets_that_call_each_other(self):
        self.project({"X.asql": "LET f(n) AS SELECT * FROM Y.g(n + 1);\nSELECT 1 AS a;",
                      "Y.asql": "LET g(n) AS SELECT * FROM X.f(n + 1);\nSELECT 1 AS a;"})
        self.assertIn("calls itself", self.asql("check")[1])

    def test_a_call_is_only_allowed_where_a_table_can_stand(self):
        self.project({"A.asql": "LET f(a, b) AS SELECT a AS x, b AS y;\nSELECT f(1, 2) AS scalar;"})
        self.assertIn("after FROM or JOIN", self.asql("compile", "A")[1])

    def test_an_argument_cannot_stand_for_a_table(self):
        self.project({"A.asql": "LET f(tbl) AS SELECT * FROM tbl;\nSELECT * FROM f(orders);"})
        self.assertIn("can't stand for a table", self.asql("compile", "A")[1])

    def test_an_empty_argument(self):
        self.project({"A.asql": "LET f(a, b) AS SELECT a AS x, b AS y;\nSELECT * FROM f(1, );"})
        self.assertIn("empty argument", self.asql("compile", "A")[1])


class MessagesTest(Case):
    def test_one_run_reports_a_problem_in_every_broken_file(self):
        self.project({"A.asql": "SELECT * FROM A.nope;", "B.asql": "IMPORT nowhere.at.all;\nSELECT 1 AS x;",
                      "C.asql": "SELECT 1 AS x;"})
        code, out = self.asql("check")
        self.assertIn("2 problems in 3 models", out)

    def test_statements_with_a_slip_get_their_own_message(self):
        for text, expected in (("BUILD TABLE;\nSELECT 1 AS x;", "expected: BUILD AS TABLE"),
                               ("USE;\nSELECT 1 AS x;", "expected: USE a.b.c"),
                               ("LET a AS SELECT 1 AS x;\nPERSIST a EVERY HOUR", "expected: PERSIST name"),
                               ("SELECT (1 AS x;\nSELECT 2;", "A.asql:1: '(' is never closed")):
            self.project({"A.asql": text})
            code, out = self.asql("check")
            self.assertEqual(code, 1)
            self.assertIn(expected, out)

    def test_the_catalog_and_built_in_columns_are_not_reported_missing(self):
        self.project({"A.asql": "SELECT name FROM sqlite_master;", "B.asql": "SELECT rowid AS rid, id FROM customers;"})
        code, out = self.asql("check")
        self.assertEqual(code, 0, out)

    def test_a_schema_file_keeps_the_schema_of_a_table(self):
        self.project({"M.asql": "SELECT id FROM raw.events;", "tables.sql": "CREATE TABLE raw.events (id INT, name TEXT);"},
                     toml='dialect = "postgres"\nschema = "tables.sql"\n')
        code, out = self.asql("check")
        self.assertEqual(code, 0, out)

    def test_passwords_are_never_printed(self):
        self.assertEqual(mask("postgresql://etl:s3cret@h:5/db"), "postgresql://etl:***@h:5/db")
        self.assertEqual(mask("postgresql://:s3cret@h/db"), "postgresql://:***@h/db")
        self.assertEqual(mask("postgresql://etl:p@ss:word@host/db"), "postgresql://etl:***@host/db")
        self.assertEqual(mask("postgresql://h/db?user=etl&password=s3cret"), "postgresql://h/db?user=etl&password=***")
        self.assertEqual(mask("shop.sqlite"), "shop.sqlite")


class ConfigTest(Case):
    def test_lines_that_cannot_be_read_stop_the_run(self):
        for toml, expected in (('databse = "t.sqlite"\n', "no setting named databse"),
                               ('db = "t.sqlite"\nshema = "s.sql"\n', "did you mean schema?"),
                               ("garbage here\n", "can't read this line"),
                               ('db = "${ASQL_NOT_SET_ANYWHERE}"\n', "is not set in the environment"),
                               ('db = "db.sqlite"\nlayout = "schema"\n', "SQLite has none"),
                               ('db = "db.sqlite"\n[prod]\n', "is not a section asql knows")):
            self.project({"A.asql": "SELECT 1 AS x;"}, toml=toml)
            code, out = self.asql("build")
            self.assertEqual(code, 1, out)
            self.assertIn(expected, out)

    def test_a_section_header_with_spaces_and_a_hash_inside_a_value(self):
        self.project({"A.asql": "SELECT 1 AS x;"}, toml='db = "my#1.sqlite"  # the dev copy\n[ env.prod ]\ndb = "prod.sqlite"\n')
        code, out = self.asql("build")
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.exists(os.path.join(self.root, "my#1.sqlite")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "prod.sqlite")))


class BuildTest(Case):
    toml = 'db = "db.sqlite"\n'

    def test_a_table_asql_did_not_make_is_never_replaced(self):
        self.project({"orders.asql": "SELECT id FROM orders WHERE status = 'paid';"})
        code, out = self.asql("build")
        self.assertEqual(code, 1)
        self.assertIn("asql did not make it", out)
        self.assertEqual(self.sql("SELECT count(*) FROM orders"), [(4,)])

    def test_adopt_takes_over_a_table_that_is_in_the_way(self):
        self.project({"Paid.asql": "SELECT id FROM orders WHERE status = 'paid';"})
        self.sql('CREATE TABLE "Paid" (old_column TEXT)')
        self.assertEqual(self.asql("build")[0], 1)
        code, out = self.asql("build", "--adopt")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.sql('SELECT count(*) FROM "Paid"'), [(2,)])
        self.assertEqual(self.asql("build")[0], 0)  # now it is asql's own

    def test_changed_tries_again_after_a_failure_that_was_in_the_data(self):
        self.project({"A.asql": "SELECT id, status FROM orders;\nEXPECT status <> 'broken';",
                      "B.asql": "SELECT count(*) AS n FROM A;"})
        self.assertEqual(self.asql("build")[0], 0)
        self.sql("INSERT INTO orders VALUES (9, 1, 'broken', 1, '2026-12-01')")
        self.assertEqual(self.asql("build")[0], 1)
        self.sql("UPDATE orders SET status = 'paid' WHERE id = 9")
        code, out = self.asql("build", "--changed")
        self.assertEqual(code, 0, out)
        self.assertIn("2 built", out)
        self.assertEqual(self.sql('SELECT n FROM "B"'), [(5,)])

    def test_a_view_is_checked_before_it_replaces_the_old_table(self):
        self.project({"A.asql": "SELECT id, amount_cents FROM orders;\nEXPECT id < 4;"})
        self.assertEqual(self.asql("build", "--no-test")[0], 0)
        self.write("A.asql", "BUILD AS VIEW;\nSELECT id, amount_cents FROM orders;\nEXPECT id < 4;")
        code, out = self.asql("build")
        self.assertEqual(code, 1)
        self.assertEqual(self.sql("SELECT type FROM sqlite_master WHERE name = 'A'"), [("table",)])
        self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name = 'A__new'"), [])

    def test_two_environments_in_one_database_do_not_share_what_is_up_to_date(self):
        self.project({"A.asql": "SELECT id FROM orders;"},
                     toml='db = "db.sqlite"\nprefix = "dev_"\n[env.prod]\nprefix = "prod_"\n')
        self.asql("build", "--changed")
        self.asql("build", "--env", "prod", "--changed")
        self.write("A.asql", "SELECT id, status FROM orders;")
        self.assertIn("built    A", self.asql("build", "--changed")[1])
        self.assertIn("built    A", self.asql("build", "--env", "prod", "--changed")[1])
        self.assertEqual(len(self.sql('SELECT * FROM "prod_A" LIMIT 1')[0]), 2)

    def test_a_table_that_only_an_expect_reads_is_built_first(self):
        self.project({"A.asql": "SELECT id FROM orders;\nEXPECT id IN (SELECT id FROM Zed);",
                      "Zed.asql": "SELECT id FROM orders;"})
        code, out = self.asql("build")
        self.assertEqual(code, 0, out)
        self.assertLess(out.index("Zed"), out.index("built    A"))
        self.sql("DELETE FROM orders WHERE id = 2; INSERT INTO orders VALUES (9, 1, 'paid', 1, '2026-12-01');")
        self.assertEqual(self.asql("build")[0], 0)

    def test_an_incremental_table_whose_by_column_is_all_null_does_not_grow_on_every_build(self):
        self.project({"Inc.asql": "BUILD AS INCREMENTAL BY amount_cents;\nSELECT id, amount_cents FROM orders WHERE id = 4;"})
        for _ in range(3):
            self.assertEqual(self.asql("build")[0], 0)
        self.assertEqual(self.sql('SELECT count(*) FROM "Inc"'), [(1,)])

    def test_a_file_named_like_the_spare_table_of_another(self):
        self.project({"A.asql": "SELECT 1 AS x;", "A__new.asql": "SELECT 2 AS x;"})
        code, out = self.asql("build")
        self.assertEqual(code, 1)
        self.assertIn("Rename the file", out)


class ScheduleTest(Case):
    FILE = ("LET a AS SELECT id FROM orders;\nLET x AS SELECT count(*) AS n FROM a;\n"
            "PERSIST a DAILY AT 07:00\nPERSIST x AFTER a DAILY AT 07:30")

    def test_a_write_in_the_night_does_not_stand_in_for_the_morning_run_that_failed(self):
        self.project({"M.asql": self.FILE})
        self.assertEqual(self.asql("refresh", "--now", "2026-12-01 08:00")[0], 0)
        self.assertEqual(self.asql("build", "--no-check")[0], 0)  # "now", well before the next morning below
        self.sql("ALTER TABLE orders RENAME TO orders_gone")
        tomorrow = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        code, out = self.asql("refresh", "--now", tomorrow + " 07:45")
        self.assertEqual(code, 1)
        self.assertIn("FAILED   M.a", out)
        self.assertIn("STALE    M.x", out)

    def test_watch_cannot_be_a_dry_run(self):
        self.project({"M.asql": self.FILE})
        code, out = self.asql("refresh", "--watch", "1", "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("can't be combined", out)

    def test_now_with_a_zone_is_explained(self):
        self.project({"M.asql": self.FILE})
        code, out = self.asql("schedule", "--now", "2026-12-01T07:30+07:00")
        self.assertEqual(code, 1)
        self.assertIn("without +07:00", out)


if __name__ == "__main__":
    unittest.main()


class FormatterTest(unittest.TestCase):
    """asql fmt may change layout, keyword case and add AS. Nothing else."""

    def same(self, src):
        from asql.tools import format_source
        self.assertEqual(format_source(src), src)

    def test_a_comment_inside_a_statement_keeps_the_statement_as_written(self):
        self.same("SELECT\n  1 AS amount;\n\nEXPECT amount >= 0            -- never negative\n   AND amount < 1000000;\n")
        self.same("CONST STATUSES = ('paid',     -- money in\n                  'shipped');\n\nSELECT\n  1 AS a;\n")
        self.same("LET revenue AS      -- set again\nSELECT 1 AS a;\n")

    def test_a_query_is_left_alone_when_the_printer_would_change_more_than_layout(self):
        self.same("select count(*), ifnull(max(amount), 0) from orders group by status;\n")  # column names
        self.same("select ifnull(max(amount), 0) as m, mod(7, 3) as r from orders o where a != 1;\n")  # functions

    def test_formatting_twice_changes_nothing_more(self):
        from asql.tools import format_source
        for src in ("SELECT id FROM orders /* all of them */;\n",
                    "-- Orders, one row each.\n\n-- only paid ones\nselect id as a from orders;\n",
                    "select id, name as n from orders o where status = 'paid' order by id;\n"):
            once = format_source(src)
            self.assertEqual(format_source(once), once)
        self.assertIn("-- Orders, one row each.\n\n-- only paid ones", format_source(
            "-- Orders, one row each.\n\n-- only paid ones\nselect id as a from orders;\n"))


class SessionTest(Case):
    def session(self, files):
        from asql import Engine, Project, Session
        self.project(files)
        self.said = []
        return Session(Project(self.root), Engine(os.path.join(self.root, "db.sqlite")), out=self.said.append)

    def feed(self, s, *lines):
        buffer = ""
        for line in lines:
            buffer, go = s.feed(buffer, line)
        return "\n".join(self.said)

    def test_a_stray_character_is_reported_and_the_next_statement_still_runs(self):
        s = self.session({})
        out = self.feed(s, "SELECT 1 AS n;", "SELECT 2 AS price_€;", "SELECT 3 AS n;")
        self.assertIn("unexpected character", out)
        self.assertRegex(out, r"\n\s+3\n")

    def test_a_let_with_arguments_can_be_set_and_called(self):
        s = self.session({})
        out = self.feed(s, "LET f(a) AS SELECT a AS n;", "SELECT * FROM f(3);")
        self.assertIn("f(a) is set", out)
        self.assertRegex(out, r"\n\s+3\n")

    def test_reload_with_a_broken_file_keeps_the_session(self):
        s = self.session({"A.asql": "SELECT 1 AS x;"})
        self.feed(s, "LET x AS SELECT 1 AS n;")
        self.write("A.asql", "SELECT (1 AS x;")
        out = self.feed(s, "\\reload", "x;")
        self.assertIn("never closed", out)
        self.assertIn("(1 row)", out)

    def test_small_numbers_are_not_shown_as_zero(self):
        from asql.engine import format_table
        text = format_table(["a", "b", "c"], [(0.0000004, 2.5, 3.0)])
        self.assertIn("4e-07", text)
        self.assertIn("2.5", text)
        self.assertRegex(text, r"\b3\b")
