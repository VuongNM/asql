"""The projects under examples/ must keep working: each one is copied, loaded, checked and built."""
import contextlib
import io
import os
import shutil
import sqlite3
import tempfile
import unittest

from asql.cli import main

try:
    import duckdb
except ImportError:
    duckdb = None

EXAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples")


def asql(*args):
    """Run one command. Returns (exit code, what it printed)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = main(list(args))
    return code or 0, out.getvalue()


class ExampleCase(unittest.TestCase):
    name = ""

    def setUp(self):
        self.root = os.path.join(tempfile.mkdtemp(), self.name)
        shutil.copytree(os.path.join(EXAMPLES, self.name), self.root,
                        ignore=shutil.ignore_patterns("*.sqlite", "*.duckdb", "*.wal", "*.html"))
        self.addCleanup(shutil.rmtree, os.path.dirname(self.root), True)

    def run_ok(self, *args):
        code, text = asql(*args, "--root", self.root)
        self.assertEqual(code, 0, text)
        return text

    def sqlite(self, db, script):
        con = sqlite3.connect(os.path.join(self.root, db))
        con.executescript(open(os.path.join(self.root, script)).read())
        con.commit()
        con.close()


class QuickstartTest(ExampleCase):
    name = "quickstart"

    def test_check_build_and_read(self):
        self.sqlite("bikes.sqlite", "seed.sql")
        self.assertIn("ok: 4 models", self.run_ok("check"))
        built = self.run_ok("build")
        self.assertIn("3 built", built)
        self.assertIn("4 checks ok", built)
        self.assertIn("Opera House", self.run_ok("run", "LongRides"))
        self.assertIn("5 checks, 0 failed", self.run_ok("test"))
        self.assertIn("0 built, 3 up to date", self.run_ok("build", "--changed"))

    def test_a_constant_can_be_set_for_one_run(self):
        self.sqlite("bikes.sqlite", "seed.sql")
        text = self.run_ok("run", "LongRides", "--set", "LONG_RIDE=40")
        self.assertIn("(3 rows)", text)


class ShopTest(ExampleCase):
    name = "shop"

    def test_check_build_and_refresh(self):
        self.sqlite("shop.sqlite", "seed.sql")
        self.assertIn("ok:", self.run_ok("check"))
        self.assertIn("built", self.run_ok("build"))
        self.run_ok("test")
        self.assertIn("revenue", self.run_ok("lineage", "core.backend.retail.RevenuePerCustomer"))
        self.assertIn("analytics.daily.Morning.orders", self.run_ok("schedule"))


@unittest.skipUnless(duckdb, "needs duckdb")
class WebEventsTest(ExampleCase):
    name = "web_events"

    def load(self, script):
        con = duckdb.connect(os.path.join(self.root, "events.duckdb"))
        con.execute(open(os.path.join(self.root, script)).read())
        con.close()

    def test_a_second_day_is_added_not_rebuilt(self):
        self.load("seed.sql")
        self.assertIn("ok: 3 models", self.run_ok("check"))
        first = self.run_ok("build")
        self.assertIn("10 rows", first)
        self.load("next_day.sql")
        second = self.run_ok("build")
        self.assertIn("13 rows", second)
        self.assertIn("2026-11-04", self.run_ok("run", "metrics.DailyActive"))


if __name__ == "__main__":
    unittest.main()
