"""EXPECT statements: data tests that run against a model's rows."""
from __future__ import annotations

from typing import Callable, List, Optional, Tuple

from .engine import Engine
from .lexer import AsqlError, source
from .parser import Expect, ModuleSource, Use
from .project import Project

SELF = "__model__"  # how an expectation's query refers to the model it belongs to


def scratch_for(project: Project, module: ModuleSource, text: str, line: int):
    """A throwaway model whose query can read the model as __model__ and its LETs by name."""
    ctx = project.scratch(module, text, line)
    s = ctx.__enter__()
    s.uses = list(module.uses) + [Use(module.path, SELF, False, line)]
    return ctx, s


def expectation_text(ex: Expect) -> Optional[str]:
    if ex.kind == "unique":
        return "SELECT count(*) FROM (SELECT 1 AS one FROM %s GROUP BY %s HAVING count(*) > 1) AS dup" % (
            SELF, ", ".join(ex.cols))
    if ex.kind == "not_null":
        return "SELECT count(*) FROM %s WHERE %s" % (SELF, " OR ".join(c + " IS NULL" for c in ex.cols))
    if ex.kind == "rows":
        return "SELECT count(*) FROM %s" % SELF
    if ex.kind == "row":
        return "SELECT count(*) FROM %s WHERE NOT (%s)" % (SELF, source(ex.body))
    return None


def reads(project: Project, module: ModuleSource) -> list:
    """The stored tables this file's EXPECT lines read, other than the file's own."""
    stored = project.targets()
    own = ("m", module.key)
    out: list = []
    for ex in module.expects:
        if ex.kind != "row":  # the other kinds only look at the file's own rows
            continue
        ctx, s = scratch_for(project, module, expectation_text(ex), ex.line)
        try:
            found = project.compile(s, lambda target: "x").externals
        except AsqlError:
            found = []  # a broken EXPECT is reported when it runs
        finally:
            ctx.__exit__(None, None, None)
        out.extend(n for n in found if n != own and n in stored and n not in out)
    return out


def label(ex: Expect) -> str:
    return " ".join(ex.text.split()[1:])


def run_expectations(project: Project, engine: Engine, module: ModuleSource,
                     external: Optional[Callable[[ModuleSource], str]] = None,
                     actual_columns: Optional[List[str]] = None) -> List[Tuple[Expect, bool, str]]:
    """[(expectation, passed, detail)]. With `external`, models are read from their tables."""
    results = []
    if module.expects and not project.has_result(module):
        raise AsqlError("EXPECT needs a query to check, but this file has none", module.file, module.expects[0].line)
    for ex in module.expects:
        if ex.kind == "columns":
            if actual_columns is None:
                actual_columns = engine.columns(
                    project.translate(project.compile(module, external).sql, engine.kind))
            want = [c.lower() for c, _ in ex.columns]
            have = [c.lower() for c in actual_columns]
            missing = [c for c in want if c not in have]
            extra = [c for c in have if c not in want]
            detail = "; ".join(x for x in (
                "missing: " + ", ".join(missing) if missing else "",
                "not declared: " + ", ".join(extra) if extra else "") if x)
            results.append((ex, not detail, detail))
            continue
        ctx, s = scratch_for(project, module, expectation_text(ex), ex.line)
        try:
            sql = project.translate(project.compile(s, external).sql, engine.kind)
        finally:
            ctx.__exit__(None, None, None)
        n = engine.query(sql)[1][0][0]
        if ex.kind == "rows":
            target = float(ex.number)
            ok = {">=": n >= target, ">": n > target, "=": n == target, "<": n < target,
                  "<=": n <= target, "<>": n != target, "!=": n != target}[ex.op]
            results.append((ex, ok, "it has %d row%s" % (n, "" if n == 1 else "s")))
        elif ex.kind == "unique":
            results.append((ex, n == 0, "%d value%s appear%s more than once" % (
                n, "" if n == 1 else "s", "s" if n == 1 else "")))
        else:
            results.append((ex, n == 0, "%d row%s break%s it" % (n, "" if n == 1 else "s", "s" if n == 1 else "")))
    return results
