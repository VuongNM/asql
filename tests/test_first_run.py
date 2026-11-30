"""Mistakes a new user makes should get one clear line, never a traceback."""
import contextlib
import io
import os
import tempfile
import unittest

from asql.cli import main


def asql(root, *args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(args) + ["--root", root])
    return code or 0, out.getvalue(), err.getvalue()


class FirstRunTest(unittest.TestCase):
    def project(self, **files):
        root = tempfile.mkdtemp()
        for name, text in files.items():
            with open(os.path.join(root, name.replace("__", ".")), "w") as fh:
                fh.write(text)
        return root

    def test_build_without_a_database_says_how_to_set_one(self):
        root = self.project(One__asql="SELECT 1 AS one;")
        code, out, err = asql(root, "build")
        self.assertEqual(code, 1)
        self.assertIn("no database is set", err)
        self.assertNotIn("Traceback", err)

    def test_run_needs_no_database(self):
        root = self.project(One__asql="SELECT 1 AS one;")
        code, out, err = asql(root, "run", "One")
        self.assertEqual(code, 0, err)
        self.assertIn("(1 row)", out)

    def test_a_missing_schema_file_is_named(self):
        root = self.project(One__asql="SELECT 1 AS one;", asql__toml='schema = "missing.sql"\n')
        code, out, err = asql(root, "check")
        self.assertEqual(code, 1)
        self.assertIn("missing.sql does not exist", err)

    def test_a_database_in_a_missing_folder(self):
        root = self.project(One__asql="SELECT 1 AS one;", asql__toml='db = "nowhere/x.sqlite"\n')
        code, out, err = asql(root, "build")
        self.assertEqual(code, 1)
        self.assertIn("can't open", err)

    def test_an_unknown_model_suggests_the_nearest(self):
        root = self.project(Orders__asql="SELECT 1 AS one;")
        code, out, err = asql(root, "compile", "Ordrs")
        self.assertEqual(code, 1)
        self.assertIn("Did you mean Orders?", err)

    def test_a_parser_error_shows_the_word_not_the_parser_object(self):
        root = self.project(Union__asql="SELECT 1 AS one;", Reads__asql="SELECT * FROM Union;")
        code, out, err = asql(root, "check")
        self.assertEqual(code, 1)
        self.assertNotIn("<Token", err)

    def test_version(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            main(["--version"])
        self.assertEqual(stop.exception.code, 0)
        self.assertIn("asql ", out.getvalue())


if __name__ == "__main__":
    unittest.main()
