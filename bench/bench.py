"""Speed test for ASQL.

    python3 bench/bench.py                 # compiler + SQLite + DuckDB
    python3 bench/bench.py --pg URL        # also Postgres (a database it may fill and empty)
    python3 bench/bench.py --rows 5000000

Part 1 times ASQL itself (reading, checking and compiling many files).
Part 2 times batch builds against real data and compares them with running
the same SQL by hand, so the cost ASQL adds is visible.
"""
import argparse
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from asql import Engine, Project  # noqa: E402
from asql.build import Runner  # noqa: E402
from asql.semantic import Checker, schema_from_sql  # noqa: E402

SCHEMA = """
CREATE TABLE orders (id INTEGER, customer_id INTEGER, status TEXT, amount_cents INTEGER, created_at TEXT);
CREATE TABLE customers (id INTEGER, name TEXT, country TEXT);
"""

MODELS = {
    "shop.Orders.asql": """
        BUILD AS INCREMENTAL BY order_id;
        SELECT id AS order_id, customer_id, status, amount_cents / 100.0 AS amount,
               substr(created_at, 1, 10) AS order_date
        FROM orders;
        EXPECT UNIQUE (order_id);
        EXPECT NOT NULL (order_id, customer_id);
        EXPECT amount >= 0;
    """,
    "shop.Customers.asql": "SELECT id AS customer_id, name, country FROM customers; EXPECT UNIQUE (customer_id);",
    "shop.RevenuePerCustomer.asql": """
        LET paid AS SELECT * FROM Orders WHERE status = 'paid';
        SELECT c.customer_id, c.country, count(p.order_id) AS orders, coalesce(sum(p.amount), 0) AS revenue
        FROM Customers c LEFT JOIN paid p ON p.customer_id = c.customer_id
        GROUP BY c.customer_id, c.country;
        EXPECT UNIQUE (customer_id);
    """,
    "shop.DailyRevenue.asql": """
        SELECT order_date, status, count(*) AS orders, sum(amount) AS revenue
        FROM Orders GROUP BY order_date, status
    """,
    "shop.TopCustomers.asql": "SELECT * FROM RevenuePerCustomer ORDER BY revenue DESC LIMIT 100",
}


def timed(fn):
    t0 = time.perf_counter()
    out = fn()
    return time.perf_counter() - t0, out


def write(root, files):
    for name, text in files.items():
        with open(os.path.join(root, name), "w") as fh:
            fh.write(text)


# ------------------------------------------------------------------ part 1


def compiler_bench(sizes):
    print("\n1. ASQL itself: read, check and compile N files (no database involved)\n")
    print("   %6s  %9s  %11s  %13s  %15s  %12s" % ("files", "read", "check names", "check columns", "compile deepest", "plan a build"))
    for n in sizes:
        root = tempfile.mkdtemp()
        files = {"l0.Base.asql": "SELECT id AS order_id, customer_id, amount_cents / 100.0 AS amount FROM orders"}
        for i in range(1, n):
            a = "l%d.M%d" % ((i - 1) // 20, i - 1) if i > 1 else "l0.Base"
            b = "l%d.M%d" % ((i // 2) // 20, i // 2) if i // 2 >= 1 and i // 2 != i - 1 and i > 2 else a
            files["l%d.M%d.asql" % (i // 20, i)] = """
                CONST FLOOR = %d;
                LET big AS SELECT order_id, customer_id, amount FROM %s WHERE amount >= FLOOR;
                LET agg AS SELECT customer_id, count(*) AS n, sum(amount) AS total FROM big GROUP BY customer_id;
                SELECT x.order_id, x.customer_id, x.amount + a.total * 0 AS amount
                FROM %s x JOIN agg a ON a.customer_id = x.customer_id;
                EXPECT amount >= 0;
            """ % (i % 7, a, b)
        write(root, files)
        t_read, p = timed(lambda: Project(root))
        t_names, _ = timed(p.check)
        t_cols, errors = timed(lambda: Checker(p, schema_from_sql(SCHEMA)).check_all())
        assert not errors, errors[:2]
        deepest = p.find("l%d.M%d" % ((n - 1) // 20, n - 1)) if n > 1 else p.find("l0.Base")
        t_compile, c = timed(lambda: Project(root).compile(deepest))
        t_plan, plan = timed(lambda: Project(root).build_plan())
        print("   %6d  %7.0f ms  %9.0f ms  %11.0f ms  %13.0f ms  %10.0f ms    (deepest query: %d steps, %d KB of SQL)"
              % (n, t_read * 1000, t_names * 1000, t_cols * 1000, t_compile * 1000, t_plan * 1000,
                 c.sql.count(" AS (\n"), len(c.sql) // 1024))
        shutil.rmtree(root)


# ------------------------------------------------------------------ part 2


def load(engine, rows, customers, start=0):
    if engine.kind == "sqlite":
        series = "WITH RECURSIVE s(i) AS (SELECT %d UNION ALL SELECT i + 1 FROM s WHERE i < %d) " 
        gen = lambda a, b: (series % (a, b), "s")
    elif engine.kind == "duckdb":
        gen = lambda a, b: ("", "range(%d, %d) AS s(i)" % (a, b + 1))
    else:
        gen = lambda a, b: ("", "generate_series(%d, %d) AS s(i)" % (a, b))
    day = ("printf('2026-%02d-%02d 10:00:00', 1 + (i % 12), 1 + (i % 28))" if engine.kind != "postgres"
           else "format('2026-%s-%s 10:00:00', lpad((1 + (i % 12))::text, 2, '0'), lpad((1 + (i % 28))::text, 2, '0'))")
    head, src = gen(start + 1, start + rows)
    engine.execute("INSERT INTO orders %sSELECT i, 1 + (i * 7) %% %d, "
                   "CASE WHEN i %% 10 < 7 THEN 'paid' WHEN i %% 10 < 9 THEN 'shipped' ELSE 'refunded' END, "
                   "100 + (i * 37) %% 500000, %s FROM %s" % (head, customers, day, src))
    if start == 0:
        head, src = gen(1, customers)
        engine.execute("INSERT INTO customers %sSELECT i, 'customer ' || i, "
                       "CASE i %% 4 WHEN 0 THEN 'VN' WHEN 1 THEN 'FR' WHEN 2 THEN 'JP' ELSE 'US' END FROM %s"
                       % (head, src))


def reset(engine):
    if engine.kind == "postgres":  # DESTRUCTIVE: empties the whole database. Only ever pass a throwaway one.
        for (s,) in engine.query("SELECT schema_name FROM information_schema.schemata "
                                 "WHERE schema_name NOT LIKE 'pg\\_%' AND schema_name <> 'information_schema'")[1]:
            engine.execute('DROP SCHEMA "%s" CASCADE' % s)
        engine.execute("CREATE SCHEMA public")
    engine.script(SCHEMA)


def build_bench(name, engine, root, rows, customers, extra):
    reset(engine)
    t_load, _ = timed(lambda: load(engine, rows, customers))
    p = Project(root, engine.kind)
    quiet = lambda line: None
    run = lambda **kw: Runner(p, engine, out=quiet).run(**kw)

    # The same SQL, run by hand: CREATE TABLE AS for each model, in order.
    plan = Runner(p, engine, out=quiet)
    steps = p.build_plan(None, ".", "", plan.layout, plan.fold)
    def by_hand():
        for st in steps:
            if st.rel.schema:
                engine.execute('CREATE SCHEMA IF NOT EXISTS "%s"' % st.rel.schema)
            engine.execute("CREATE TABLE %s AS\n%s" % (st.name, p.translate(st.sql, engine.kind)))
    t_hand, _ = timed(by_hand)
    for st in reversed(steps):
        engine.execute("DROP TABLE %s" % st.name)

    t_first, ok = timed(lambda: run(test=False))
    assert ok
    t_again, ok = timed(lambda: run(test=False, full=True))   # replaces all five tables
    t_checked, ok = timed(lambda: run(full=True))             # same, plus 6 EXPECT checks
    assert ok
    t_noop, _ = timed(lambda: run(changed=True))          # nothing to do
    load(engine, extra, customers, start=rows)
    orders = [p.find("shop.Orders")]
    t_incr, ok = timed(lambda: run(selected=orders, test=False))
    orders_table = next(st.name for st in steps if st.module.path[-1] == "Orders")
    stored = engine.query('SELECT count(*) FROM %s' % orders_table)[1][0][0]
    assert ok and stored == rows + extra, stored
    t_full, _ = timed(lambda: run(selected=orders, test=False, full=True))
    return [name, t_load, t_hand, t_first, t_again, t_checked, t_noop, t_incr, t_full]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=1000000)
    ap.add_argument("--customers", type=int, default=50000)
    ap.add_argument("--extra", type=int, default=10000, help="new orders for the incremental test")
    ap.add_argument("--pg", help="postgresql:// URL of a database this script may fill and empty")
    ap.add_argument("--files", default="50,200,800")
    ap.add_argument("--skip-compiler", action="store_true")
    args = ap.parse_args()

    if not args.skip_compiler:
        compiler_bench([int(x) for x in args.files.split(",")])

    print("\n2. Batch builds: %s orders, %s customers, 5 models (seconds)\n"
          % (format(args.rows, ","), format(args.customers, ",")))
    root = tempfile.mkdtemp()
    write(root, MODELS)
    work = tempfile.mkdtemp()
    targets = [("SQLite", lambda: Engine(os.path.join(work, "b.sqlite")))]
    try:
        import duckdb  # noqa: F401
        targets.append(("DuckDB", lambda: Engine(os.path.join(work, "b.duckdb"))))
    except ImportError:
        pass
    if args.pg:
        targets.append(("Postgres", lambda: Engine(args.pg)))
    heads = ["", "load data", "SQL by hand", "first build", "rebuild all", "rebuild all + checks", "--changed, nothing to do",
             "+%s rows incremental" % format(args.extra, ","), "same table, full rebuild"]
    results = [build_bench(name, make(), root, args.rows, args.customers, args.extra) for name, make in targets]
    width = max(len(h) for h in heads)
    print("   %s  %s" % (" " * width, "  ".join("%9s" % r[0] for r in results)))
    for i in range(1, len(heads)):
        print("   %s  %s" % (heads[i].ljust(width), "  ".join("%9.2f" % r[i] for r in results)))
    print("\n   'SQL by hand' is CREATE TABLE AS for the same five queries with no checks and no swap.")
    print("   'rebuild all' replaces five existing tables; the gap to 'SQL by hand' is what ASQL adds.")
    print("   The last two rows time the 1M-row Orders table alone: adding the new rows vs rebuilding it.")
    shutil.rmtree(root)
    shutil.rmtree(work)


if __name__ == "__main__":
    main()
