"""Batch mode: turn every model into a table, safely.

- A new table is built beside the old one and takes its place only when it is
  complete and its EXPECT checks pass, so a failed run leaves the old data.
- BUILD AS INCREMENTAL adds only new rows.
- --changed skips models that are already up to date, which also resumes a
  run that failed half-way.
- refresh() writes the PERSIST tables whose schedule says they are due.
- BigQuery has no transaction around CREATE and DROP, so there every swap is
  one statement that replaces the table in a single step.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import time
import uuid
from typing import Callable, Dict, List, Optional

from .engine import Engine
from .expect import label, reads as expect_reads, run_expectations
from .lexer import AsqlError
from . import schedule
from .parser import ModuleSource
from .project import MAX_NAME, Project, Rel, Step, Target, quote_name

STATE = "_asql_state"
RUNS = "_asql_runs"
STAGE = "_asql_stage"


class CheckFailed(AsqlError):
    pass


class Refused(AsqlError):
    """Something asql will not do, however often it is asked. Never retried."""


class Runner:
    def __init__(self, project: Project, engine: Engine, out: Callable[[str], None] = print,
                 sep: str = ".", prefix: str = "", layout: Optional[str] = None, cascade: bool = False,
                 clock: Callable[[], datetime.datetime] = datetime.datetime.now):
        self.project = project
        self.clock = clock
        self.engine = engine
        self.out = out
        self.sep = sep
        self.prefix = prefix
        # On Postgres a namespace becomes a schema; elsewhere the whole path is the table name.
        self.layout = layout or ("schema" if engine.kind == "postgres" else "flat")
        self.fold = engine.kind == "postgres"
        self.cascade = cascade
        self.adopt = False  # --adopt: take over a table that is in the way and that asql did not make
        self._stored: Optional[Dict[str, str]] = None
        text, whole, key = "TEXT", "INTEGER", " PRIMARY KEY"
        if engine.kind == "bigquery":
            text, whole, key = "STRING", "INT64", ""
            engine.create_schema(engine.default_schema)
        engine.execute("CREATE TABLE IF NOT EXISTS %s (model %s%s, fingerprint %s, built_at %s, inputs %s, "
                       "kind %s)" % (STATE, text, key, text, text, text, text))
        engine.execute("CREATE TABLE IF NOT EXISTS %s (run_id %s, model %s, status %s, row_count %s, ms %s, "
                       "logged_at %s, detail %s)" % (RUNS, text, text, text, whole, whole, text, text))

    # --------------------------------------------------------------- state

    def rel(self, m) -> Rel:
        """Where a model or a persisted variable is stored (anything with a .path)."""
        return self.project.relation(m, self.sep, self.prefix, self.layout, self.fold, self.engine.kind)

    def namer(self, m) -> str:
        """The stored table's name as it goes into compiled SQL, which is in the files' own dialect."""
        return self.rel(m).ref(self.project.dialect)

    def key(self, label: str) -> str:
        """The name a table is stored under, which is what the state is kept by.

        Keeping it by the file's name would let two environments in one database
        (prefix dev_ and prefix prod_) pass each other off as up to date.
        """
        if self._stored is None:
            self._stored = {t.label: self.rel(t).label for t in self.project.targets().values()}
        return self._stored.get(label, label)

    def _built(self, state: Dict[str, tuple]) -> schedule.Built:
        """When each table of this project was last written, by the file's name."""
        times = schedule.built_times(state)
        self.key("")
        return {label: times[stored] for label, stored in self._stored.items() if stored in times}

    def plan(self, selected=None, targets=None, upstream: bool = True) -> List[Step]:
        plan = self.project.build_plan(selected, self.sep, self.prefix, self.layout, self.fold,
                                       targets=targets, upstream=upstream, engine=self.engine.kind)
        plan = self._order_for_checks(plan)
        taken = {s.rel.label.lower(): s for s in plan}
        for step in plan:
            for suffix in ("__new", "__stage"):
                other = taken.get(step.rel.label.lower() + suffix)
                if other is not None:
                    raise AsqlError("%s is the name asql uses while it builds %s. Rename the file."
                                    % (other.rel.label, step.label), other.module.file)
        if self.engine.kind == "bigquery":
            for step in plan:
                if step.rel.schema and not re.match(r"\w+$", step.rel.schema, re.ASCII):
                    raise AsqlError("'%s' can't be a BigQuery dataset: only letters, digits and _ are allowed. "
                                    "Change the prefix or the folder name." % step.rel.schema, step.module.file)
        if self.engine.kind == "postgres":
            for step in plan:
                longest = max(len(step.rel.schema.encode()), len(step.rel.table.encode()) + len("__new"))
                if longest > MAX_NAME:
                    raise AsqlError("%s is too long a name for Postgres (%d bytes, limit %d). "
                                    "Shorten the path or the prefix." % (step.rel.label, longest, MAX_NAME),
                                    step.module.file)
        return plan

    def _order_for_checks(self, plan: List[Step]) -> List[Step]:
        """An EXPECT may read a table the query itself does not. Build that one first too."""
        targets = self.project.targets()
        changed = False
        for step in plan:
            if not step.expects:
                continue
            for node in expect_reads(self.project, step.module):
                dep = targets[node].label
                if dep != step.label and dep not in step.deps:
                    step.deps.append(dep)
                    step.for_checks.append(dep)
                    changed = True
        if not changed:
            return plan
        here = {s.label for s in plan}
        done: set = set()
        ordered: List[Step] = []
        waiting = list(plan)
        while waiting:
            ready = [s for s in waiting if all(d in done or d not in here for d in s.deps)]
            if not ready:  # two files check each other: keep the order the queries need
                for s in plan:
                    s.deps = [d for d in s.deps if d not in s.for_checks]
                return plan
            for s in ready:
                ordered.append(s)
                done.add(s.label)
            waiting = [s for s in waiting if s.label not in done]
        return ordered

    def _state(self) -> Dict[str, tuple]:
        rows = self.engine.query("SELECT model, fingerprint, built_at, inputs, kind FROM %s" % STATE)[1]
        return {r[0]: r[1:] for r in rows}

    def _kind(self, step: Step, view: bool) -> str:
        if view:
            return "view"
        return step.build.kind if step.build else "table"

    def _fingerprint(self, step: Step, kind: str) -> str:
        b = step.build
        parts = [step.sql, kind, b.by or "" if b else "", ",".join(b.key) if b else ""]
        parts += [e.text for e in step.expects]
        return hashlib.sha1("\x00".join(parts).encode()).hexdigest()

    def _record_sql(self, run_id: str, model: str, status: str, rows, ms: int, detail: str = "") -> str:
        lit = self.engine.lit
        at = self.clock().isoformat(timespec="microseconds")  # runs in the same second still sort
        return "INSERT INTO %s VALUES (%s, %s, %s, %s, %d, %s, %s)" % (
            RUNS, lit(run_id), lit(model), lit(status), "NULL" if rows is None else int(rows), ms,
            lit(at), lit(detail))

    def _record(self, run_id: str, model: str, status: str, rows, ms: int, detail: str = "") -> None:
        self.engine.execute(self._record_sql(run_id, model, status, rows, ms, detail))

    # ----------------------------------------------------------------- run

    def run(self, selected: Optional[List[ModuleSource]] = None, full: bool = False,
            changed: bool = False, view: bool = False, test: bool = True, retries: int = 0,
            keep_going: bool = False, targets: Optional[List[Target]] = None, adopt: bool = False) -> bool:
        """Build everything (or `selected` files, or single `targets`) now, whatever the schedule says."""
        self.adopt = adopt
        plan = self.plan(selected, targets)
        state = self._state()
        run_id = uuid.uuid4().hex[:12]
        width = max((len(s.label) for s in plan), default=0)
        blocked: Dict[str, str] = {}  # table -> why it can't be built
        counts = {"built": 0, "current": 0, "failed": 0, "skipped": 0}
        schemas: set = set()
        started = time.time()

        for step in plan:
            model = step.label
            shown = model.ljust(width)
            cause = next((d for d in step.deps if d in blocked), None)
            if cause is not None or (counts["failed"] and not keep_going):
                why = "needs %s" % cause if cause else "not run"
                blocked[model] = why
                counts["skipped"] += 1
                self._record(run_id, model, "skipped", None, 0, why)
                self.out("  skipped  %s  %s" % (shown, why))
                continue
            kind = self._kind(step, view)
            old = state.get(self.key(model))
            if changed and not full and old is not None and old[0] == self._fingerprint(step, kind) \
                    and json.loads(old[2] or "{}") == self._inputs(step, state) \
                    and self.engine.relation_kind(step.rel.schema, step.rel.table) == \
                    ("view" if kind == "view" else "table"):
                counts["current"] += 1
                self._record(run_id, model, "current", None, 0)
                self.out("  current  %s" % shown)
                continue
            if self._attempt(step, kind, run_id, shown, state, schemas, full, test, retries):
                counts["built"] += 1
            else:
                blocked[model] = "failed"
                counts["failed"] += 1

        took = time.time() - started
        parts = ["%d built" % counts["built"]]
        for k in ("current", "failed", "skipped"):
            if counts[k]:
                parts.append("%d %s" % (counts[k], "up to date" if k == "current" else k))
        self.out("%s in %s (%.1f s)" % (", ".join(parts), self.engine.label, took))
        if counts["failed"]:
            self.out("Old tables were left as they were. Fix the problem, then run: asql build --changed")
        return counts["failed"] == 0

    def _inputs(self, step: Step, state: Dict[str, tuple]) -> Dict[str, Optional[str]]:
        return {d: (state.get(self.key(d)) or (None, None))[1] for d in step.deps}

    def _attempt(self, step: Step, kind: str, run_id: str, shown: str, state: Dict[str, tuple],
                 schemas: set, full: bool, test: bool, retries: int, extra: str = "") -> bool:
        """Build one table, record what happened and print one line. False when it failed."""
        model = step.label
        fingerprint = self._fingerprint(step, kind)
        inputs = self._inputs(step, state)
        t0 = time.time()
        attempt = 0
        while True:
            try:
                if step.rel.schema and step.rel.schema not in schemas:
                    self.engine.create_schema(step.rel.schema)
                    schemas.add(step.rel.schema)
                self._refuse_strangers(step, state)
                note = self._build(step, kind, full, test)
                break
            except (CheckFailed, Refused) as e:
                note = None
                error = e.message
                break
            except AsqlError as e:
                attempt += 1
                if attempt > retries:
                    note = None
                    error = e.message
                    break
                self.out("  retry    %s  (%s)" % (shown, e.message))
                time.sleep(min(2 ** attempt * 0.25, 5))
        ms = int((time.time() - t0) * 1000)
        if note is None:
            # The old table stays, but it is no longer "up to date": the next --changed must try again
            # even if the fix was in the data and no file changed.
            self.engine.batch([
                "UPDATE %s SET fingerprint = 'failed' WHERE model = %s" % (STATE, self.engine.lit(self.key(model))),
                self._record_sql(run_id, model, "failed", None, ms, error)])
            if self.key(model) in state:
                state[self.key(model)] = ("failed",) + tuple(state[self.key(model)][1:])
            self.out("  FAILED   %s  %s" % (shown, error))
            return False
        note = "  ".join(x for x in (note, extra) if x)
        rows = self.engine.query("SELECT count(*) FROM %s" % step.name)[1][0][0]
        built_at = self.clock().isoformat(timespec="microseconds")
        lit = self.engine.lit
        self.engine.batch([
            "DELETE FROM %s WHERE model = %s" % (STATE, lit(self.key(model))),
            "INSERT INTO %s VALUES (%s, %s, %s, %s, %s)" % (
                STATE, lit(self.key(model)), lit(fingerprint), lit(built_at),
                lit(json.dumps(inputs, sort_keys=True)), lit(kind)),
            self._record_sql(run_id, model, "built", rows, ms, note)])
        state[self.key(model)] = (fingerprint, built_at, json.dumps(inputs), kind)
        self.out("  built    %s  %7d %s  %5d ms  %s" % (shown, rows, "row " if rows == 1 else "rows", ms, note))
        return True

    def _refuse_strangers(self, step: Step, state: Dict[str, tuple]) -> None:
        """Never replace a table or view that asql did not make.

        A file named orders.asql next to a raw table called orders would otherwise
        overwrite the raw data with its own result.
        """
        if self.adopt or self.key(step.label) in state:
            return
        kind = self.engine.relation_kind(step.rel.schema, step.rel.table)
        if kind:
            raise Refused("a %s named %s is already in the database, and asql did not make it, so it "
                          "is left alone. Rename the file or set a prefix in asql.toml. If it really is "
                          "this file's old output, run the build once with --adopt." % (kind, step.rel.label))

    # ------------------------------------------------------------ schedule

    def schedule(self, now: Optional[datetime.datetime] = None) -> List[tuple]:
        """[(step, status)] for every PERSIST that has a schedule, inputs first."""
        now = now or self.clock()
        wanted = [t for t in self.project.targets().values() if t.persist is not None and t.persist.every]
        plan = self.plan(targets=wanted, upstream=False)
        built = self._built(self._state())
        watched = {s.label: s.persist.at for s in plan}
        return [(s, schedule.status(s, now, built, watched)) for s in plan]

    def refresh(self, now: Optional[datetime.datetime] = None, dry_run: bool = False, test: bool = True,
                retries: int = 0, on_stale: str = "fail") -> bool:
        """Write the scheduled PERSIST tables that are due. False when one failed or is stale.

        A table is stale when its time has come but something it waits for has not
        been refreshed that day. ON STALE FAIL (the default) leaves the old table and
        reports it; WARN writes it anyway with a warning; IGNORE writes it and says nothing.
        """
        if now is not None:  # a pretend moment also stamps what gets written
            real, self.clock = self.clock, lambda: now
            try:
                return self.refresh(None, dry_run, test, retries, on_stale)
            finally:
                self.clock = real
        wanted = [t for t in self.project.targets().values() if t.persist is not None and t.persist.every]
        if not wanted:
            self.out("Nothing is scheduled. Add a line like  PERSIST name DAILY AT 07:00;  to the end of a file.")
            return True
        plan = self.plan(targets=wanted, upstream=False)
        state = self._state()
        watched = {s.label: s.persist.at for s in plan}
        run_id = uuid.uuid4().hex[:12]
        width = max(len(s.label) for s in plan)
        counts = {"built": 0, "warned": 0, "fresh": 0, "waiting": 0, "stale": 0, "failed": 0}
        schemas: set = set()
        for step in plan:
            shown = step.label.ljust(width)
            st = schedule.status(step, self.clock(), self._built(state), watched)
            extra = ""
            if st.state == "fresh":
                counts["fresh"] += 1
                self.out("  fresh    %s  %s" % (shown, st.why))
                continue
            if st.state == "waiting":
                counts["waiting"] += 1
                self.out("  waiting  %s  %s" % (shown, st.why))
                continue
            if st.state == "stale":
                policy = step.persist.on_stale or on_stale
                if policy == "fail":
                    counts["stale"] += 1
                    if not dry_run:
                        self._record(run_id, step.label, "stale", None, 0, st.why)
                    self.out("  STALE    %s  %s. Not written; the old table is still there." % (shown, st.why))
                    continue
                if policy == "warn":
                    counts["warned"] += 1
                    extra = "old input: " + st.why
                    self.out("  WARNING  %s  %s. Written anyway (ON STALE WARN)." % (shown, st.why))
            if dry_run:  # later tables see this one as written, as they would in a real run
                counts["built"] += 1
                state[self.key(step.label)] = (None, self.clock().isoformat(), None, None)
                self.out("  due      %s  %s" % (shown, extra or ("" if st.state == "stale" else st.why)))
                continue
            if self._attempt(step, "table", run_id, shown, state, schemas, False, test, retries, extra):
                counts["built"] += 1
            else:
                counts["failed"] += 1
        words = [("built", "would be written" if dry_run else "written"),
                 ("warned", "from an old input"), ("fresh", "fresh"),
                 ("waiting", "waiting"), ("stale", "stale"), ("failed", "failed")]
        self.out("%s in %s" % (", ".join("%d %s" % (counts[k], w) for k, w in words if counts[k]),
                               self.engine.label))
        if counts["failed"]:
            self.out("A failed table keeps its old rows and is tried again on the next refresh.")
        return not (counts["failed"] or counts["stale"])

    # ---------------------------------------------------------- one model

    def _checks(self, step: Step, test: bool, read_from: Rel, columns: List[str]) -> str:
        """Run the EXPECT lines against `read_from`: the new table, before it replaces the old one."""
        m = step.module
        if not test or not step.expects:
            return ""
        here = read_from.ref(self.project.dialect)
        external = lambda other: here if other.node == ("m", m.key) else self.namer(other)
        failed = [(ex, detail) for ex, ok, detail in
                  run_expectations(self.project, self.engine, m, external, columns) if not ok]
        if failed:
            raise CheckFailed("; ".join("EXPECT %s: %s" % (label(ex), detail) for ex, detail in failed))
        n = len(m.expects)
        return "%d check%s ok" % (n, "" if n == 1 else "s")

    def _drop(self, rel: Rel) -> None:
        kind = self.engine.relation_kind(rel.schema, rel.table)
        if not kind:
            return
        try:
            self.engine.execute("DROP %s %s%s" % (kind.upper(), rel.sql, " CASCADE" if self.cascade else ""))
        except AsqlError as e:
            if "depend" in e.message:
                raise AsqlError("%s can't be replaced because other things in the database are built "
                                "on it and its columns changed. Run again with --cascade to drop them too "
                                "(models that read it are rebuilt in the same run). Database said: %s"
                                % (rel.label, e.message.split(": ", 1)[-1]))
            raise

    def _build(self, step: Step, kind: str, full: bool, test: bool) -> str:
        e = self.engine
        if e.kind == "bigquery":
            return self._build_bigquery(step, kind, full, test)
        rel = step.rel
        name = rel.sql
        sql = self.project.translate(step.sql, e.kind)
        b = step.build
        existing = e.relation_kind(rel.schema, rel.table)

        if kind == "view":
            # Make the view under a spare name, check that, and only then take the old one away.
            spare = rel.plus("__new")
            e.begin()
            try:
                self._drop(spare)
                e.execute("CREATE VIEW %s AS\n%s" % (spare.sql, sql))
                note = self._checks(step, test, spare, e.columns("SELECT * FROM %s" % spare.sql))
                e.execute("DROP VIEW %s" % spare.sql)
                replaced = False
                if e.kind == "postgres" and existing == "view":
                    # Other views may be built on this one. Replacing it in place keeps them,
                    # and Postgres allows it as long as the columns stay the same.
                    e.execute("SAVEPOINT asql_view")
                    try:
                        e.execute("CREATE OR REPLACE VIEW %s AS\n%s" % (name, sql))
                        replaced = True
                    except AsqlError:
                        e.execute("ROLLBACK TO SAVEPOINT asql_view")
                if not replaced:
                    self._drop(rel)
                    e.execute("CREATE VIEW %s AS\n%s" % (name, sql))
                e.commit()
            except AsqlError:
                e.rollback()
                raise
            return ("view  " + note).strip()

        if kind == "incremental" and existing == "table" and not full:
            new_cols = [c.lower() for c in e.columns(sql)]
            old_cols = [c.lower() for c in e.columns("SELECT * FROM %s" % name)]
            if new_cols != old_cols:
                raise AsqlError("its columns changed (%s -> %s). Rebuild it once with: asql build --full %s"
                                % (", ".join(old_cols), ", ".join(new_cols), step.label))
            op = ">=" if b.key else ">"
            newest = "(SELECT max(%s) FROM %s)" % (b.by, name)
            e.try_execute("DROP TABLE IF EXISTS %s" % STAGE)
            e.begin()
            try:
                e.execute("CREATE TEMP TABLE %s AS SELECT * FROM (\n%s\n) AS q WHERE %s %s %s "
                          "OR NOT EXISTS (SELECT 1 FROM %s)" % (STAGE, sql, b.by, op, newest, name))
                added = e.query("SELECT count(*) FROM %s" % STAGE)[1][0][0]
                if b.key:
                    keys = ", ".join(b.key)
                    left = "(%s)" % keys if len(b.key) > 1 else keys
                    e.execute("DELETE FROM %s WHERE %s IN (SELECT %s FROM %s)" % (name, left, keys, STAGE))
                e.execute("INSERT INTO %s SELECT * FROM %s" % (name, STAGE))
                note = self._checks(step, test, rel, old_cols)
                e.execute("DROP TABLE %s" % STAGE)
                e.commit()
            except AsqlError:
                e.rollback()
                e.try_execute("DROP TABLE IF EXISTS %s" % STAGE)
                raise
            return ("%s  %s" % (_added(added, b.key), note)).strip()

        new = rel.plus("__new")
        if e.relation_kind(new.schema, new.table):
            e.execute("DROP TABLE %s" % new.sql)
        e.execute("CREATE TABLE %s AS\n%s" % (new.sql, sql))
        try:
            note = self._checks(step, test, new, e.columns("SELECT * FROM %s" % new.sql))
            # On Postgres, views and grants are tied to the table itself, so when the columns are
            # the same we refill the existing table instead of replacing it.
            refill = (e.kind == "postgres" and existing == "table" and
                      e.column_signature(rel.schema, rel.table) == e.column_signature(new.schema, new.table))
            e.begin()
            try:
                if refill:
                    e.execute("TRUNCATE %s" % name)
                    e.execute("INSERT INTO %s SELECT * FROM %s" % (name, new.sql))
                    e.execute("DROP TABLE %s" % new.sql)
                else:
                    self._drop(rel)
                    e.execute("ALTER TABLE %s RENAME TO %s" % (new.sql, quote_name(rel.table)))
                e.commit()
            except AsqlError:
                e.rollback()
                raise
        except AsqlError:
            e.try_execute("DROP TABLE IF EXISTS %s" % new.sql)
            raise
        if e.kind == "postgres":
            e.try_execute("ANALYZE %s" % name)
        return note


    def _build_bigquery(self, step: Step, kind: str, full: bool, test: bool) -> str:
        """The same promise as _build, kept without transactions.

        The new rows go into a table beside the real one; once the checks pass,
        CREATE OR REPLACE TABLE ... COPY puts it in place in one step (a copy is free).
        """
        e = self.engine
        rel = step.rel
        name = rel.sql
        sql = self.project.translate(step.sql, e.kind)
        b = step.build
        existing = e.relation_kind(rel.schema, rel.table)

        if kind == "view":
            # A view can't lean on the default dataset, so every table in it gets one.
            body = e.qualify(sql)
            spare = rel.plus("__new")
            try:
                if e.relation_kind(spare.schema, spare.table) == "table":
                    e.execute("DROP TABLE %s" % spare.sql)
                # Under a spare name first: if the SQL or a check fails, the old one is untouched.
                e.execute("CREATE OR REPLACE VIEW %s AS\n%s" % (spare.sql, body))
                note = self._checks(step, test, spare, e.columns("SELECT * FROM %s" % spare.sql))
                if existing == "table":
                    e.execute("DROP TABLE %s" % name)
                e.execute("CREATE OR REPLACE VIEW %s AS\n%s" % (name, body))
            finally:
                e.try_execute("DROP VIEW IF EXISTS %s" % spare.sql)
            return ("view  " + note).strip()

        new = rel.plus("__new")
        stage = rel.plus("__stage")
        adding = kind == "incremental" and existing == "table" and not full
        added = None
        try:
            if adding:
                cols = [c.lower() for c in e.columns("SELECT * FROM %s" % name)]
                new_cols = [c.lower() for c in e.columns(sql)]
                if new_cols != cols:
                    raise AsqlError("its columns changed (%s -> %s). Rebuild it once with: asql build --full %s"
                                    % (", ".join(cols), ", ".join(new_cols), step.label))
                op = ">=" if b.key else ">"
                newest = "(SELECT max(%s) FROM %s)" % (b.by, name)
                e.execute("CREATE OR REPLACE TABLE %s AS SELECT * FROM (\n%s\n) AS q WHERE %s %s %s "
                          "OR NOT EXISTS (SELECT 1 FROM %s)" % (stage.sql, sql, b.by, op, newest, name))
                added = e.query("SELECT count(*) FROM %s" % stage.sql)[1][0][0]
                if not added:  # nothing new: the table stays as it is
                    return ("%s  %s" % (_added(0, b.key), self._checks(step, test, rel, cols))).strip()
                e.execute("DROP TABLE IF EXISTS %s" % new.sql)
                e.execute("CREATE TABLE %s CLONE %s" % (new.sql, name))  # a clone costs nothing
                if b.key:
                    same = " AND ".join("s.%s = t.%s" % (k, k) for k in b.key)
                    e.execute("DELETE FROM %s t WHERE EXISTS (SELECT 1 FROM %s s WHERE %s)"
                              % (new.sql, stage.sql, same))
                e.execute("INSERT INTO %s SELECT * FROM %s" % (new.sql, stage.sql))
            else:
                e.execute("CREATE OR REPLACE TABLE %s AS\n%s" % (new.sql, sql))
                cols = e.columns("SELECT * FROM %s" % new.sql)
            note = self._checks(step, test, new, cols)
            if existing == "view":
                e.execute("DROP VIEW %s" % name)
            e.execute("CREATE OR REPLACE TABLE %s COPY %s" % (name, new.sql))
        finally:
            e.try_execute("DROP TABLE IF EXISTS %s" % new.sql)
            if adding:
                e.try_execute("DROP TABLE IF EXISTS %s" % stage.sql)
        return note if added is None else ("%s  %s" % (_added(added, b.key), note)).strip()


def _added(count: int, key) -> str:
    """What an incremental build says it did. With a KEY some of the rows replace stored ones."""
    return "%d merged" % count if key and count else "+%d new" % count


def last_runs(engine: Engine, count: int = 1) -> List[tuple]:
    if not engine.relation_kind("", RUNS):
        return []
    tie = ", max(rowid) DESC" if engine.kind == "sqlite" else ""
    ids = [r[0] for r in engine.query(
        "SELECT run_id FROM %s GROUP BY run_id ORDER BY max(logged_at) DESC%s LIMIT %d" % (RUNS, tie, count))[1]]
    out = []
    for run_id in ids:
        out.extend(engine.query("SELECT run_id, model, status, row_count, ms, logged_at, detail FROM %s "
                                "WHERE run_id = %s" % (RUNS, engine.lit(run_id)))[1])
    return out
