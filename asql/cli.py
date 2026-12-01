"""Command line for ASQL."""
from __future__ import annotations

import argparse
import datetime
import json
import difflib
import os
import re
import sys
import time
from typing import Dict, List, Optional

from . import schedule, tools
from .build import RUNS, STATE, Runner, last_runs
from .engine import Engine, bigquery_target, format_table, kind_of
from .expect import label, run_expectations
from .lexer import AsqlError
from .parser import STALE_WORDS
from .project import Project
from .semantic import Checker, schema_from_sql
from .shell import Session, tree

CONFIG = "asql.toml"


def find_root(start: str) -> str:
    d = os.path.abspath(start)
    while True:
        if os.path.exists(os.path.join(d, CONFIG)):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return os.path.abspath(start)
        d = parent


KEYS = ("db", "engine", "schema", "dialect", "sep", "prefix", "layout", "timezone", "on_stale")


def _toml_value(text: str, where: str) -> str:
    """The value of one `key = value` line: "quoted", 'quoted' or a bare word. A # after it is a comment."""
    text = text.strip()
    if text[:1] in ("\"", "'"):
        end = text.find(text[0], 1)
        rest = text[end + 1:].strip() if end > 0 else "x"
        if end < 0 or (rest and not rest.startswith("#")):
            raise AsqlError("%s: can't read the value %s. Write it as  key = \"value\"" % (where, text))
        return text[1:end]
    return text.split("#", 1)[0].strip()


def read_config(root: str, env: Optional[str] = None) -> Dict[str, str]:
    """asql.toml: `key = "value"` lines, plus [env.NAME] sections that override them.

    A line that can't be read is an error. A typo that is skipped in silence sends
    the next build to the wrong database.
    """
    conf: Dict[str, str] = {}
    sections: Dict[str, Dict[str, str]] = {}
    section = None
    path = os.path.join(root, CONFIG)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8-sig") as fh:
                lines = fh.read().split("\n")
        except UnicodeDecodeError:
            raise AsqlError("%s is not UTF-8 text" % CONFIG)
        for number, line in enumerate(lines, 1):
            where = "%s:%d" % (CONFIG, number)
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            head = re.match(r"\[\s*([\w.-]+)\s*\]\s*(#.*)?$", text)
            if head:
                section = head.group(1)
                if not re.match(r"env\.[\w-]+$", section):
                    raise AsqlError("%s: [%s] is not a section asql knows. Sections are named [env.NAME]."
                                    % (where, section))
                sections.setdefault(section, {})
                continue
            m = re.match(r"(\w+)\s*=\s*(.*)$", text)
            if not m:
                raise AsqlError("%s: can't read this line: %s" % (where, text))
            if m.group(1) not in KEYS:
                near = (difflib.get_close_matches(m.group(1).lower(), KEYS, n=1, cutoff=0.6)
                        or [k for k in KEYS if k.startswith(m.group(1)[:2].lower())])
                raise AsqlError("%s: asql has no setting named %s%s. The settings are: %s." % (
                    where, m.group(1), " (did you mean %s?)" % near[0] if near else "", ", ".join(KEYS)))
            (sections[section] if section else conf)[m.group(1)] = _toml_value(m.group(2), where)
    if env:
        if "env." + env not in sections:
            have = ", ".join(s[4:] for s in sections if s.startswith("env.")) or "none"
            raise AsqlError("asql.toml has no [env.%s] section (it has: %s)" % (env, have))
        conf.update(sections["env." + env])

    def from_environment(v) -> str:
        # ${NAME} is read from the environment, so passwords stay out of the file.
        if v.group(1) not in os.environ:
            raise AsqlError("%s uses ${%s}, but %s is not set in the environment" % (CONFIG, v.group(1), v.group(1)))
        return os.environ[v.group(1)]

    return {k: re.sub(r"\$\{(\w+)\}", from_environment, v) for k, v in conf.items()}


class Context:
    def __init__(self, args):
        self.args = args
        self.root = os.path.realpath(args.root or find_root(os.getcwd()))
        self.conf = read_config(self.root, getattr(args, "env", None))
        flag, setting = getattr(args, "db", None), self.conf.get("db")
        if getattr(args, "engine", None):
            self.kind = args.engine
        elif flag or (setting and "://" in setting):
            self.kind = kind_of(flag or setting)  # --db and a URL say what they are
        else:
            self.kind = self.conf.get("engine") or kind_of(setting)
        if self.kind not in ("sqlite", "duckdb", "postgres", "bigquery"):
            raise AsqlError("asql.toml: engine must be sqlite, duckdb, postgres or bigquery, not '%s'" % self.kind)
        # The files are written in the database's own SQL unless asql.toml says otherwise.
        self.project = Project(self.root, self.conf.get("dialect", self.kind))
        for pair in getattr(args, "set", None) or []:
            if "=" not in pair:
                raise AsqlError("--set needs NAME=VALUE, got '%s'" % pair)
            name, value = pair.split("=", 1)
            self.project.set_constant(name.strip(), value)
        self.sep = getattr(args, "sep", None) or self.conf.get("sep", ".")
        self.prefix = self.conf.get("prefix", "")
        self.layout = self.conf.get("layout") or ("schema" if self.kind == "postgres" else "flat")
        if self.layout not in ("flat", "schema"):
            raise AsqlError("asql.toml: layout must be flat or schema, not '%s'" % self.layout)
        if self.layout == "schema" and self.kind == "sqlite":
            raise AsqlError("asql.toml: layout = \"schema\" needs a database with schemas. SQLite has none.")

    def _path(self, value: str) -> str:
        if os.path.isabs(value) or value == ":memory:" or "://" in value:
            return value
        return os.path.join(self.root, value)

    def db_path(self) -> Optional[str]:
        if getattr(self.args, "db", None):
            return self.args.db
        return self._path(self.conf["db"]) if self.conf.get("db") else None

    def engine(self) -> Engine:
        return Engine(self.db_path(), self.kind)

    def clock(self):
        """Schedules use the machine's time, or `timezone` from asql.toml (e.g. Asia/Ho_Chi_Minh)."""
        zone = self.conf.get("timezone")
        if not zone:
            return datetime.datetime.now
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(zone)
        except Exception:
            raise AsqlError("asql.toml: '%s' is not a known timezone (use a name like Asia/Ho_Chi_Minh)" % zone)
        return lambda: datetime.datetime.now(tz).replace(tzinfo=None)

    def on_stale(self) -> str:
        value = (self.conf.get("on_stale") or "fail").upper()
        if value not in STALE_WORDS:
            raise AsqlError("asql.toml: on_stale must be fail, warn or ignore, not '%s'" % value.lower())
        return STALE_WORDS[value]

    def runner(self, cascade: bool = False) -> Runner:
        if not self.db_path():
            raise AsqlError("no database is set, so there is nowhere to write tables. "
                            "Add  db = \"my.sqlite\"  to asql.toml, or pass --db FILE_OR_URL.")
        return Runner(self.project, self.engine(), sep=self.sep, prefix=self.prefix, layout=self.layout,
                      cascade=cascade, clock=self.clock())

    def sources(self):
        """Columns of the real tables: from the schema file, else the database. (sources, where)"""
        if self.conf.get("schema") and not getattr(self.args, "db", None):
            if not os.path.isfile(self._path(self.conf["schema"])):
                raise AsqlError("asql.toml: the schema file %s does not exist (looked in %s)"
                                % (self.conf["schema"], self.root))
            with open(self._path(self.conf["schema"]), encoding="utf-8") as fh:
                return schema_from_sql(fh.read(), self.project.dialect), self.conf["schema"]
        db = self.db_path()
        if db and ("://" in db or os.path.exists(db)):
            engine = Engine(db, self.kind)
            built = {STATE, RUNS}  # tables that batch mode made are not "real tables"
            if engine.relation_kind("", STATE):
                for (stored,) in engine.query("SELECT model FROM %s" % STATE)[1]:
                    raw = stored.lower()
                    built.update((raw, raw + "__new", raw + "__stage"))
            where = engine.label if "://" in db else os.path.basename(db)
            found = {t: c for t, c in engine.schema().items() if t not in built}
            engine.close()
            return found, where
        return None, None

    def checker(self) -> Checker:
        return Checker(self.project, self.sources()[0], self.home())

    def home(self) -> Optional[str]:
        """Where a table written without a schema lives. None = whatever the dialect says."""
        if self.kind == "bigquery" and self.db_path():
            return bigquery_target(self.db_path())[1]  # the dataset in `db`
        return None


def _report(errors: List[AsqlError]) -> None:
    for e in sorted(errors, key=lambda e: (e.file or "", e.line or 0)):
        print("error: %s" % e, file=sys.stderr)


# ---------------------------------------------------------------- commands


def cmd_ls(args) -> None:
    print(tree(Context(args).project))


def cmd_compile(args) -> None:
    project = Context(args).project
    sql = project.compile(project.find(args.model)).sql
    print(project.translate(sql, args.to or project.dialect) + ";")


def cmd_run(args) -> None:
    ctx = Context(args)
    engine = ctx.engine()
    sql = ctx.project.translate(ctx.project.compile(ctx.project.find(args.model)).sql, engine.kind)
    limit = max(args.limit, 0)
    cols, rows = engine.query(sql, limit + 1 if limit else None)
    more = bool(limit) and len(rows) > limit
    print(format_table(cols, rows[:limit] if limit else rows, more))


def cmd_build(args) -> int:
    ctx = Context(args)
    project = ctx.project
    selected = [t for name in args.models for t in project.find_targets(name)] or None
    if args.dry_run:
        for step in project.build_plan(None, ctx.sep, ctx.prefix, ctx.layout, ctx.kind == "postgres",
                                       targets=selected, engine=ctx.kind):
            kind = "VIEW" if args.view or (step.build and step.build.kind == "view") else "TABLE"
            sql = project.translate(step.sql, args.to or project.dialect)
            print("DROP %s IF EXISTS %s;\nCREATE %s %s AS\n%s;\n" % (kind, step.name, kind, step.name, sql))
        return 0
    if not args.no_check:
        errors = project.problems() or ctx.checker().check_all()
        if errors:
            _report(errors)
            print("Nothing was built. Fix the problems above, or skip this with --no-check.", file=sys.stderr)
            return 1
    runner = ctx.runner(args.cascade)
    ok = runner.run(targets=selected, full=args.full, changed=args.changed, view=args.view,
                    test=not args.no_test, retries=args.retries, keep_going=args.keep_going,
                    adopt=args.adopt)
    return 0 if ok else 1


def _moment(text: Optional[str]) -> Optional[datetime.datetime]:
    if not text:
        return None
    try:
        moment = datetime.datetime.fromisoformat(text.strip())
    except ValueError:
        raise AsqlError("--now needs a date and time like \"2026-11-30 07:30\", got '%s'" % text)
    if moment.tzinfo is not None:
        raise AsqlError("--now takes the time as the project's clock shows it, without +07:00 or Z. "
                        "Set timezone in asql.toml to choose the zone.")
    return moment


def cmd_refresh(args) -> int:
    ctx = Context(args)
    ctx.project.check()
    runner = ctx.runner()
    now = _moment(args.now)
    if args.watch is None:
        ok = runner.refresh(now, dry_run=args.dry_run, test=not args.no_test, retries=args.retries,
                            on_stale=ctx.on_stale())
        return 0 if ok else 1
    if args.dry_run or now is not None:
        raise AsqlError("--watch keeps writing for real, so it can't be combined with --dry-run or --now")
    every = max(args.watch, 1)
    print("Refreshing every %d seconds. Stop with Ctrl-C." % every, flush=True)
    runner.engine.close()
    try:
        while True:
            lines: List[str] = []
            try:
                ctx.project.reload()
                ctx.project.check()
                # A new connection each round: DuckDB lets one process hold the file, and a
                # watcher that kept it would lock out every other asql command.
                runner = ctx.runner()
                runner.out = lines.append
                try:
                    runner.refresh(test=not args.no_test, retries=args.retries, on_stale=ctx.on_stale())
                finally:
                    runner.engine.close()
            except AsqlError as e:  # a half-saved file, a database that is busy: say so and try again
                lines.append("  FAILED   %s" % e)
            busy = [l for l in lines if l.split()[:1] and l.split()[0] in
                    ("built", "FAILED", "STALE", "WARNING", "retry")]
            if busy:  # quiet rounds print nothing
                print(ctx.clock()().strftime("%Y-%m-%d %H:%M"))
                print("\n".join(busy), flush=True)
            time.sleep(every)
    except KeyboardInterrupt:
        return 0


def cmd_schedule(args) -> int:
    ctx = Context(args)
    ctx.project.check()
    runner = ctx.runner()
    now = _moment(args.now) or runner.clock()
    rows = []
    built = schedule.built_times(runner._state())
    for step, st in runner.schedule(now):
        p = step.persist
        policy = p.on_stale or ctx.on_stale()
        rows.append((step.rel.label, p.when(), ", ".join(step.after), schedule.stamp(built.get(step.label)),
                     st.state, st.why, policy))
    if not rows:
        print("Nothing is scheduled. Add a line like  PERSIST name DAILY AT 07:00;  to the end of a file.")
        return 0
    print("As of %s:" % schedule.stamp(now))
    print(format_table(["table", "when", "after", "last written", "state", "why", "if stale"], rows))
    print("\n`asql refresh` writes what is due. Run it every few minutes from cron, for example:\n"
          "  */5 * * * * cd %s && asql refresh\nor keep `asql refresh --watch` running." % ctx.root)
    return 0


def cmd_test(args) -> int:
    ctx = Context(args)
    project, engine = ctx.project, ctx.engine()
    models = [project.find(m) for m in args.models] or [m for m in project.models() if m.expects]
    width = max((len(".".join(m.path)) for m in models), default=0)
    failed = total = 0
    for m in models:
        for ex, ok, detail in run_expectations(project, engine, m):
            total += 1
            failed += 0 if ok else 1
            print("  %s  %s  %s%s" % ("ok  " if ok else "FAIL", ".".join(m.path).ljust(width), label(ex),
                                     "" if ok else "   (%s)" % detail))
    print("%d check%s, %d failed" % (total, "" if total == 1 else "s", failed))
    return 1 if failed else 0


def cmd_log(args) -> None:
    rows = last_runs(Context(args).engine(), args.runs)
    if not rows:
        print("no builds recorded yet")
        return
    rows = [r[:5] + (str(r[5])[:19],) + r[6:] for r in rows]  # the time to the second is enough to read
    print(format_table(["run", "model", "status", "rows", "ms", "at", "detail"], rows))


def cmd_shell(args) -> None:
    ctx = Context(args)
    engine = ctx.engine()
    if args.init:
        with open(args.init, encoding="utf-8") as fh:
            engine.script(fh.read())
    session = Session(ctx.project, engine)
    if args.model:
        session.load(ctx.project.find(args.model))
    session.loop()


def cmd_check(args) -> int:
    try:
        ctx = Context(args)
    except AsqlError as e:
        if not args.json:
            raise
        root = args.root or find_root(os.getcwd())  # an editor still needs the problem as JSON
        print(json.dumps([{"file": os.path.join(root, e.file) if e.file else None,
                           "line": e.line or 1, "message": e.message}]))
        return 1
    project = ctx.project
    errors: List[AsqlError] = []
    n = len(project.models())
    errors.extend(project.problems())
    sources, where = ctx.sources()
    checker = Checker(project, sources, ctx.home())
    if not errors:
        errors = checker.check_all()
    if args.json:
        print(json.dumps([{"file": os.path.join(project.root, e.file) if e.file else None,
                           "line": e.line or 1, "message": e.message} for e in errors]))
        return 1 if errors else 0
    if errors:
        _report(errors)
        print("%d problem%s in %d model%s" % (len(errors), "" if len(errors) == 1 else "s",
                                             n, "" if n == 1 else "s"), file=sys.stderr)
        return 1
    known = sum(1 for v in checker._cols.values() if v is not None)
    print("ok: %d model%s, %d of %d results have known columns" % (
        n, "" if n == 1 else "s", known, len(checker._cols)))
    if sources is None:
        print("Names and syntax were checked. To check tables, columns and types too, "
              "pass --db or set schema or db in asql.toml.")
    else:
        print("Tables, columns and types were checked against %s." % where)
    return 0


def cmd_lineage(args) -> None:
    ctx = Context(args)
    rows = ctx.checker().lineage(ctx.project.find(args.model), args.column)
    width = max(len(name) for name, _, _, _ in rows)
    twidth = max(len(t) for _, t, _, _ in rows)
    for name, typ, leaves, via in rows:
        print("%s  %s  <- %s" % (name.ljust(width), typ.ljust(twidth),
                                 ", ".join(leaves) if leaves else "(not from a column)"))
        if args.column and via:
            print("%s  passes through: %s" % (" " * (width + twidth + 2), " -> ".join(reversed(via))))


def cmd_fmt(args) -> int:
    changed = tools.format_files(Context(args).project, args.paths, args.check)
    for f in changed:
        print(("would format " if args.check else "formatted ") + f)
    if not changed:
        print("nothing to format")
    return 1 if args.check and changed else 0


def cmd_docs(args) -> None:
    ctx = Context(args)
    page = tools.docs_html(ctx.project, ctx.checker())
    out = args.out or os.path.join(ctx.root, "asql-docs.html")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    print("wrote %s" % out)


def cmd_graph(args) -> None:
    print(tools.mermaid(Context(args).project))


def cmd_def(args) -> int:
    found = tools.definition(Context(args).project, args.file, args.line, args.col)
    if args.json:
        print(json.dumps(found))
    elif found:
        print("%s:%d  %s %s" % (found["file"], found["line"], found["kind"], found["name"]))
    else:
        print("nothing is defined at that position")
    return 0 if found else 1


# -------------------------------------------------------------------- main


def _common(p: argparse.ArgumentParser, db: bool = False) -> None:
    p.add_argument("--root", help="project folder (default: nearest folder with asql.toml, else here)")
    p.add_argument("--env", help="use the [env.NAME] section of asql.toml (e.g. --env prod)")
    p.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                   help="override a CONST, e.g. --set MIN_AMOUNT=50 or --set a.b.Model.RATE=0.2")
    if db:
        p.add_argument("--db", help="database file, postgresql:// URL or bigquery://project/dataset "
                                    "(default: db in asql.toml, else in-memory)")
        p.add_argument("--engine", choices=["sqlite", "duckdb", "postgres", "bigquery"], help="default: worked out from --db")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="asql", description="SQL with variables (LET), constants (CONST) and deep namespaces. "
                                 "Run `asql COMMAND --help` for the options of one command.")
    from . import __version__
    parser.add_argument("--version", action="version", version="asql " + __version__)
    sub = parser.add_subparsers(dest="command")

    def add(name, fn, help, db=False):
        p = sub.add_parser(name, help=help)
        p.set_defaults(fn=fn)
        return p, db

    def done(pair):
        _common(pair[0], pair[1])

    done(add("ls", cmd_ls, "show the hierarchy of models"))

    p = add("check", cmd_check, "check names, syntax, tables, columns and types; runs nothing", True)
    p[0].add_argument("--json", action="store_true", help="print problems as JSON (for editors)")
    done(p)

    p = add("compile", cmd_compile, "print the plain SQL for one model")
    p[0].add_argument("model", help="dotted name (core.backend.retail.Orders) or a file path")
    p[0].add_argument("--to", metavar="DIALECT", help="translate for duckdb, postgres, bigquery, snowflake, ...")
    done(p)

    p = add("run", cmd_run, "run one model and print its rows", True)
    p[0].add_argument("model")
    p[0].add_argument("--limit", type=int, default=0)
    done(p)

    p = add("build", cmd_build, "batch mode: turn every .asql file into a table", True)
    a = p[0].add_argument
    a("models", nargs="*", help="only these models or persisted tables (a.b.File.variable), "
      "and what they read (default: all)")
    a("--changed", action="store_true", help="skip models that are already up to date; also resumes a failed run")
    a("--full", action="store_true", help="rebuild incremental models from scratch")
    a("--view", action="store_true", help="create views instead of tables")
    a("--sep", help="separator in table names. Default '.' gives \"core.backend.retail.Orders\"; "
      "use __ for core__backend__retail__Orders")
    a("--retries", type=int, default=0, help="try a failing model again this many times")
    a("--keep-going", action="store_true", help="after a failure, still build what does not depend on it")
    a("--cascade", action="store_true", help="when a table's columns changed and other things are built on it, "
      "drop those too")
    a("--adopt", action="store_true", help="replace a table or view that is in the way and that asql did not make")
    a("--no-test", action="store_true", help="skip EXPECT checks")
    a("--no-check", action="store_true", help="skip the static check that runs first")
    a("--dry-run", action="store_true", help="print a plain SQL script, change nothing")
    a("--to", metavar="DIALECT", help="with --dry-run: translate the script for another database")
    done(p)

    p = add("refresh", cmd_refresh, "write the PERSIST tables whose schedule says they are due", True)
    a = p[0].add_argument
    a("--watch", nargs="?", type=int, const=60, metavar="SECONDS",
      help="keep running and refresh every SECONDS (default 60)")
    a("--dry-run", action="store_true", help="say what would be written, change nothing")
    a("--now", metavar="\"YYYY-MM-DD HH:MM\"", help="pretend it is this moment")
    a("--retries", type=int, default=0, help="try a failing table again this many times")
    a("--no-test", action="store_true", help="skip EXPECT checks")
    done(p)

    p = add("schedule", cmd_schedule, "the PERSIST tables: when they are due and how fresh they are", True)
    p[0].add_argument("--now", metavar="\"YYYY-MM-DD HH:MM\"", help="show it as of this moment")
    done(p)

    p = add("test", cmd_test, "run EXPECT checks without building anything", True)
    p[0].add_argument("models", nargs="*")
    done(p)

    p = add("log", cmd_log, "what the last build did", True)
    p[0].add_argument("-n", "--runs", type=int, default=1, help="how many runs to show")
    done(p)

    p = add("shell", cmd_shell, "interactive session", True)
    p[0].add_argument("model", nargs="?", help="start with this model's variables loaded")
    p[0].add_argument("--init", help="SQL script to run first (e.g. seed data)")
    done(p)

    p = add("lineage", cmd_lineage, "which real columns each output column comes from", True)
    p[0].add_argument("model")
    p[0].add_argument("column", nargs="?", help="one column, with the path it takes")
    done(p)

    p = add("fmt", cmd_fmt, "format .asql files in place")
    p[0].add_argument("paths", nargs="*", help="files or folders (default: the whole project)")
    p[0].add_argument("--check", action="store_true", help="only report; exit 1 if a file would change")
    done(p)

    p = add("docs", cmd_docs, "write one HTML page describing every model", True)
    p[0].add_argument("--out", help="default: asql-docs.html in the project folder")
    done(p)

    done(add("graph", cmd_graph, "print the dependency graph as Mermaid text"))

    p = add("def", cmd_def, "where the name at FILE LINE COL is defined (for editors)")
    p[0].add_argument("file")
    p[0].add_argument("line", type=int)
    p[0].add_argument("col", type=int)
    p[0].add_argument("--json", action="store_true")
    done(p)

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 1
    try:
        return args.fn(args) or 0
    except AsqlError as e:
        print("error: %s" % e, file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
        return 130
    except OSError as e:
        print("error: %s" % e, file=sys.stderr)
        return 1
    except Exception as e:  # a bug in asql itself: say so, and keep the traceback one switch away
        if os.environ.get("ASQL_DEBUG"):
            raise
        print("error: asql hit a bug (%s: %s).\nRun it again with ASQL_DEBUG=1 to see the traceback, and please "
              "report it at https://github.com/VuongNM/asql/issues" % (type(e).__name__, e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
