"""Interactive session: set variables, look inside them, walk the hierarchy."""
from __future__ import annotations

import dataclasses
import sys
from typing import Callable, Dict, List, Optional

from .engine import Engine, format_table
from .lexer import AsqlError, source, tokenize
from .parser import Decl, ModuleSource, Query, Use, parse_statement, split_statements
from .project import SESSION_KEY, Project
from .semantic import Checker

HELP = """\
Type ASQL and end it with ;

  LET big AS SELECT * FROM orders WHERE amount > 100;   set a table variable
  CONST min_amount = 100;                               set a constant
  SELECT * FROM big;                                    run a query
  big;                                                  show what a variable holds
  core.backend.retail.Orders;                           show what a model holds
  USE core.backend.retail;                              then write retail.Orders

Commands (no ; needed):

  \\vars            every variable and constant in this session
  \\d NAME          definition, columns and inputs of a variable or model
  \\sql NAME        the plain SQL that NAME compiles to (also: \\sql SELECT ...)
  \\lineage NAME [COLUMN]   which real columns each column comes from
  \\ls [PATH]       what lives in a namespace
  \\cd PATH         move into a namespace, so its models need no prefix (\\cd .. goes up)
  \\tree            the whole hierarchy
  \\load MODEL      bring a model's LETs and CONSTs into this session
  \\tables          real tables in the database
  \\reload          re-read the .asql files
  \\reset           forget this session's variables
  \\q               quit"""


class Session:
    def __init__(self, project: Project, engine: Engine,
                 out: Callable[[str], None] = print, row_limit: int = 50):
        self.project = project
        self.engine = engine
        self.out = out
        self.row_limit = row_limit
        self.module = ModuleSource(SESSION_KEY, "<session>")
        self.module.namespace = ()
        project.modules[SESSION_KEY] = self.module
        self.root = ("m", SESSION_KEY)
        self.info: Dict[tuple, str] = {}  # node -> columns or value

    # ------------------------------------------------------------- helpers

    @property
    def prompt(self) -> str:
        ns = ".".join(self.module.namespace)
        return "asql %s> " % ns if ns else "asql> "

    def _compile(self, text: str) -> str:
        self.module.query = tokenize(text, "<session>", dialect=self.project.dialect)
        self.project.forget(self.root)
        try:
            return self.project.compile(self.module).sql
        finally:
            self.module.query = None
            self.project.forget(self.root)

    def _with_query(self, text: str, fn):
        """Run fn while `text` is the session's query, so it can be analysed like a model."""
        self.module.query = tokenize(text, "<session>", dialect=self.project.dialect)
        self.project.forget(self.root)
        try:
            return fn()
        finally:
            self.module.query = None
            self.project.forget(self.root)

    def _static(self, name: str):
        """Columns with types worked out without running anything. Raises on a mistake."""
        checker = Checker(self.project, self.engine.schema(), self.engine.default_schema)
        cols = self._with_query("SELECT * FROM " + name, lambda: checker.columns(self.root))
        if checker.errors:
            raise AsqlError(checker.errors[0].message)
        return cols

    def _resolve(self, name: str):
        return self.project.resolve(self.module, len(self.module.decls),
                                    tuple(name.split(".")), {"m", "l", "c"})

    def _describe_value(self, nid, name: str) -> str:
        """Column list for a table-like thing, the value for a constant."""
        if nid[0] == "c":
            cols, rows = self.engine.query(self._compile("SELECT %s AS value" % name))
            if len(cols) == 1 and len(rows) == 1:
                return repr(rows[0][0]) if isinstance(rows[0][0], str) else str(rows[0][0])
            return "(%d values)" % (len(cols) * len(rows))
        typed = self._static(name)
        names = self.engine.columns(self._compile("SELECT * FROM " + name))
        if typed and [c.lower() for c, _ in typed] == [n.lower() for n in names]:
            return ", ".join(c if t == "?" else "%s %s" % (c, t) for c, t in typed)
        return ", ".join(names)

    def _info(self, d: Decl) -> str:
        nid = self.project.node_of(self.module, d)
        if nid not in self.info:
            try:
                self.info[nid] = self._describe_value(nid, d.name)
            except AsqlError as e:
                self.info[nid] = "error: %s" % e.message
        return self.info[nid]

    # ---------------------------------------------------------- statements

    def run(self, text: str) -> None:
        """Run one or more ;-separated statements."""
        for stmt in split_statements(tokenize(text, "<session>", dialect=self.project.dialect), "<session>"):
            self.statement(stmt)

    def statement(self, stmt) -> None:
        item = parse_statement(stmt, "<session>")
        if isinstance(item, Use):
            if not any(k[: len(item.path)] == item.path for k in self.project.modules):
                raise AsqlError("nothing lives under %s" % ".".join(item.path))
            self.module.uses.append(item)
            if item.star:
                self.out("everything in %s can now be used by its short name" % ".".join(item.path))
            else:
                self.out("%s now means %s" % (item.alias, ".".join(item.path)))
            return
        if isinstance(item, Decl):
            self.module.add(item)
            nid = self.project.node_of(self.module, item)
            if item.params is not None:  # nothing to look at until it is called
                self.project.analyze(nid)
                self.info[nid] = "call it with %s(%s)" % (item.name, ", ".join(item.params))
                self.out("%s(%s) is set." % (item.name, ", ".join(item.params)))
                return
            try:
                self.info[nid] = self._describe_value(nid, item.name)
            except AsqlError:
                self.module.decls.pop()
                self.project.forget(nid)
                raise
            if item.kind == "const":
                self.out("%s = %s" % (item.name, self.info[nid]))
            else:
                self.out("%s is set. Columns: %s" % (item.name, self.info[nid]))
            return
        if not isinstance(item, Query):
            raise AsqlError("%s belongs in an .asql file. The session never writes tables."
                            % type(item).__name__.upper())
        sig = [t for t in item.tokens if t.is_sig]
        only_name = all(t.kind == "ident" or t.is_punct(".") for t in sig)
        text = source(item.tokens)
        if only_name:
            nid = self._resolve(text)
            if nid is not None and nid[0] == "c":
                text = "SELECT %s AS %s" % (text, sig[-1].text)
            else:
                text = "SELECT * FROM " + text
        cols, rows = self.engine.query(self._compile(text), self.row_limit + 1)
        more = len(rows) > self.row_limit
        self.out(format_table(cols, rows[: self.row_limit], more))

    def load(self, model: ModuleSource) -> None:
        for u in model.uses:
            self.module.uses.append(u)
        for d in model.decls:
            self.module.add(dataclasses.replace(d))
        self.module.namespace = model.namespace
        self.out("loaded %d variable%s from %s. Type \\vars to see them."
                 % (len(model.decls), "" if len(model.decls) == 1 else "s", ".".join(model.path)))

    # ------------------------------------------------------- meta commands

    def meta(self, line: str) -> bool:
        """Run a backslash command. Returns False when the session should end."""
        parts = line.strip().lstrip("\\").split(None, 1)
        cmd = parts[0].lower() if parts else ""
        arg = parts[1].strip().rstrip(";").strip() if len(parts) > 1 else ""
        if cmd in ("q", "quit", "exit"):
            return False
        if cmd in ("h", "help", "?"):
            self.out(HELP)
        elif cmd == "vars":
            self._vars()
        elif cmd == "d":
            self._describe(arg)
        elif cmd == "sql":
            self._sql(arg)
        elif cmd == "lineage":
            self._lineage(arg)
        elif cmd == "ls":
            self._ls(arg)
        elif cmd == "cd":
            self._cd(arg)
        elif cmd == "tree":
            self.out(tree(self.project))
        elif cmd == "load":
            self.load(self.project.find(arg))
        elif cmd == "tables":
            rows = self.engine.tables()
            self.out("\n".join("  %-5s %s" % (kind, name) for name, kind in rows) or "(no tables)")
        elif cmd == "reload":
            self.project.reload()
            self.info = {}
            self.out("re-read %d models" % len(self.project.models()))
        elif cmd == "reset":
            self.module.decls = []
            self.module.uses = []
            self.info = {}
            self.project._cache = {}
            self.out("session variables cleared")
        else:
            self.out("unknown command \\%s. Type \\help." % cmd)
        return True

    def _vars(self) -> None:
        decls = self.module.current()
        if not decls:
            self.out("no variables yet. Try: LET x AS SELECT 1 AS n;")
            return
        width = max(len(d.name) for d in decls)
        for d in decls:
            label = "LET  " if d.kind == "let" else "CONST"
            redefined = "  (set %d times)" % d.version if d.version > 1 else ""
            self.out("  %s  %s  %s%s" % (label, d.name.ljust(width), self._info(d), redefined))

    def _need(self, name: str):
        if not name:
            raise AsqlError("give a name, for example: \\d orders")
        nid = self._resolve(name)
        if nid is None:
            raise AsqlError("'%s' is not a variable or model here%s"
                            % (name, self.project._did_you_mean([name])))
        return nid

    def _describe(self, name: str) -> None:
        nid = self._need(name)
        p = self.project
        m = p.modules[nid[1]]
        if nid[0] == "m":
            self.out("%s  (model, %s)" % (".".join(m.path), m.file))
            for d in m.current():
                self.out("  %s %s" % (d.kind.upper().ljust(5), d.name))
            deps = sorted({p.display(x) for d in m.decls for x in p.dependencies(p.node_of(m, d))
                           if x[1] != m.key} | {p.display(x) for x in p.dependencies(nid) if x[1] != m.key})
        else:
            d = p.decl(nid)
            self.out(d.text + ";")
            deps = sorted(p.display(x) for x in p.dependencies(nid))
        if nid[0] == "c":
            self.out("value:   " + self._describe_value(nid, name))
        else:
            self.out("columns: " + self._describe_value(nid, name))
        self.out("reads:   " + (", ".join(deps) if deps else "only real tables or nothing"))

    def _sql(self, arg: str) -> None:
        if not arg:
            raise AsqlError("give a name or a query, for example: \\sql orders")
        sig = [t for t in tokenize(arg, dialect=self.project.dialect) if t.is_sig]
        if all(t.kind == "ident" or t.is_punct(".") for t in sig):
            nid = self._need(arg)
            arg = ("SELECT %s AS value" if nid[0] == "c" else "SELECT * FROM %s") % arg
        self.out(self._compile(arg))

    def _lineage(self, arg: str) -> None:
        parts = arg.split()
        if not parts:
            raise AsqlError("give a name, for example: \\lineage orders amount")
        self._need(parts[0])
        column = parts[1] if len(parts) > 1 else None
        checker = Checker(self.project, self.engine.schema(), self.engine.default_schema)
        rows = self._with_query("SELECT * FROM " + parts[0],
                                lambda: checker.lineage(self.module, column))
        width = max(len(r[0]) for r in rows)
        for name, typ, leaves, via in rows:
            self.out("  %s  <- %s" % (name.ljust(width), ", ".join(leaves) or "(not from a column)"))
            if column and via:
                self.out("  %s  passes through: %s" % (" " * width, " -> ".join(reversed(via))))

    def _children(self, ns: tuple):
        spaces, models = set(), []
        for m in self.project.models():
            if m.path[: len(ns)] == ns and len(m.path) > len(ns):
                if len(m.path) == len(ns) + 1:
                    models.append(m)
                else:
                    spaces.add(m.path[len(ns)])
        return sorted(spaces), models

    def _path(self, arg: str) -> tuple:
        ns = list(self.module.namespace)
        if not arg or arg == "/":
            return () if arg else tuple(ns)
        for seg in arg.split("."):
            if seg == "" and ns:
                ns.pop()
            elif seg:
                ns.append(seg)
        return tuple(ns)

    def _ls(self, arg: str) -> None:
        ns = self._path(arg) if arg else self.module.namespace
        if arg and not self._children(ns)[0] and not self._children(ns)[1]:
            ns = tuple(arg.split("."))
        spaces, models = self._children(ns)
        if not spaces and not models:
            raise AsqlError("nothing lives under %s" % (".".join(ns) or "the root"))
        for s in spaces:
            self.out("  %s." % s)
        for m in models:
            names = ", ".join(d.name for d in m.current())
            self.out("  %s%s" % (m.path[-1], "   (%s)" % names if names else ""))

    def _cd(self, arg: str) -> None:
        if arg in ("", "/"):
            ns = ()
        elif arg == "..":
            ns = self.module.namespace[:-1]
        else:
            ns = self.module.namespace + tuple(arg.split("."))
            if not any(self._children(ns)):
                ns = tuple(arg.split("."))
        if ns and not any(self._children(ns)):
            raise AsqlError("nothing lives under %s" % ".".join(ns))
        self.module.namespace = ns
        self.project._cache = {}
        self.info = {}
        self.out("now in %s" % (".".join(ns) or "the root"))

    # ----------------------------------------------------------- the loop

    def complete_words(self) -> List[str]:
        words = ["\\" + c for c in ("vars", "d", "sql", "lineage", "ls", "cd", "tree", "load", "tables",
                                    "reload", "reset", "help", "q")]
        words += [d.name for d in self.module.current()]
        for m in self.project.models():
            dotted = ".".join(m.path)
            words.append(dotted)
            words.extend(dotted + "." + d.name for d in m.current())
            ns = self.module.namespace
            if m.path[: len(ns)] == ns:
                words.append(".".join(m.path[len(ns):]))
        return sorted(set(words))

    def feed(self, buffer: str, line: str):
        """Add a line of input. Returns (new buffer, keep_going)."""
        stripped = line.strip()
        if buffer.strip() and stripped.lower() in ("\\q", "\\quit", "quit", "exit"):
            return "", False  # a way out of a statement that was never finished
        if not buffer.strip():
            if stripped.startswith("\\") or stripped.lower() in ("help", "quit", "exit"):
                try:
                    return "", self.meta(stripped)
                except AsqlError as e:
                    self.out("error: %s" % e.message)
                    return "", True
            if not stripped:
                return "", True
        buffer += line + "\n"
        try:
            tokens = tokenize(buffer, "<session>", dialect=self.project.dialect)
        except AsqlError as e:
            if "never closed" in e.message:
                return buffer, True  # an open string or comment: wait for more
            self.out("error: %s" % e.message)  # a stray character: say so, don't swallow what follows
            return "", True
        sig = [t for t in tokens if t.is_sig]
        depth = sum(1 if t.is_punct("(") else -1 if t.is_punct(")") else 0 for t in sig)
        if not sig or not sig[-1].is_punct(";") or depth > 0:
            return buffer, True
        try:
            self.run(buffer)
        except AsqlError as e:
            self.out("error: %s" % e.message)
        return "", True

    def loop(self) -> None:
        interactive = sys.stdin.isatty()
        if interactive:
            try:
                import readline

                def completer(text, state):
                    hits = [w for w in self.complete_words() if w.startswith(text)]
                    return hits[state] if state < len(hits) else None

                readline.set_completer_delims(" \t\n;(),")
                readline.set_completer(completer)
                readline.parse_and_bind("bind ^I rl_complete" if "libedit" in (readline.__doc__ or "")
                                        else "tab: complete")
            except ImportError:
                pass
            self.out("ASQL shell. %d models under %s. \\help for help, \\q to quit."
                     % (len(self.project.models()), self.project.root))
        buffer = ""
        while True:
            try:
                line = input((self.prompt if not buffer else "   ...> ") if interactive else "")
            except EOFError:
                if buffer.strip():
                    self.feed(buffer, ";")
                break
            except KeyboardInterrupt:
                buffer = ""
                self.out("")
                continue
            try:
                buffer, go = self.feed(buffer, line)
            except KeyboardInterrupt:  # Ctrl-C stops the query, not the session
                buffer, go = "", True
                self.out("stopped")
            if not go:
                break


def tree(project: Project) -> str:
    lines: List[str] = []
    shown = set()
    for m in project.models():
        for depth in range(1, len(m.path)):
            prefix = m.path[:depth]
            if prefix not in shown:
                shown.add(prefix)
                lines.append("  " * (depth - 1) + prefix[-1] + ".")
        names = ", ".join(d.name for d in m.current())
        lines.append("  " * (len(m.path) - 1) + m.path[-1] + ("   (%s)" % names if names else ""))
        for p in m.persists:
            lines.append("  " * len(m.path) + "-> table %s%s" % (
                ".".join(m.path + (m.final_binding(p.key).name,)), "   " + p.when() if p.every else ""))
    return "\n".join(lines) or "(no .asql files)"
