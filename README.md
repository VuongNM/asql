# ASQL

[![tests](https://github.com/VuongNM/asql/actions/workflows/tests.yml/badge.svg)](https://github.com/VuongNM/asql/actions/workflows/tests.yml)

ASQL is SQL with variables. You can give a query a name (`LET`), give a value
a name (`CONST`), and split a project into files that read each other. It
compiles to ordinary SQL and runs on the database you already use.

```sql
-- shop/Orders.asql
CONST LIVE = ('paid', 'shipped');
CONST BIG_ORDER = 10000;

LET counted AS
SELECT * FROM orders WHERE status IN LIVE;

LET big AS
SELECT * FROM counted WHERE amount_cents >= BIG_ORDER;

SELECT * FROM counted;

EXPECT UNIQUE (id);
EXPECT amount_cents >= 0;
```

There is also a short page about it: https://vuongnm.github.io/asql/

## Why it is built this way

Two reasons: to organize SQL code better, and to help you write better SQL.
Most of what ASQL does or refuses to do comes from one of them.

### 1. Organizing the code

SQL has no good way to reuse a piece of a query. A CTE only lives inside one
statement. A number like "a big order is 10000 or more" can't be named at all.
In a real project you end up pasting the same lines into every report:

```sql
-- revenue.sql
SELECT customer_id, sum(amount_cents)
FROM orders
WHERE status IN ('paid', 'shipped')
GROUP BY customer_id;

-- big_spenders.sql
SELECT customer_id, count(*)
FROM orders
WHERE status IN ('paid', 'shipped') AND amount_cents >= 10000
GROUP BY customer_id;
```

Then the rule changes and you go looking for every copy.

In ASQL the rule lives in one file, `shop/Orders.asql` above. Other files read
it by name:

```sql
-- reports/Revenue.asql
SELECT customer_id, sum(amount_cents) AS revenue
FROM shop.Orders.counted
GROUP BY customer_id;
```

```sql
-- reports/BigSpenders.asql
SELECT customer_id, count(*) AS big_orders
FROM shop.Orders.big
GROUP BY customer_id;
```

`shop.Orders.big` is the `LET big` inside `shop/Orders.asql`. The path of a
file is its name, and we did that on purpose. There is no list of models to
keep up to date and no `ref()` to call. When you read a name you already know
which file to open.

Your database never sees any of this. It gets plain SQL:

```
$ asql compile reports.BigSpenders
WITH
  shop__Orders__counted AS (
    SELECT * FROM orders WHERE status IN ('paid', 'shipped')
  ),
  shop__Orders__big AS (
    SELECT * FROM shop__Orders__counted AS counted WHERE amount_cents >= 10000
  )
SELECT customer_id, count(*) AS big_orders
FROM shop__Orders__big AS big
GROUP BY customer_id;
```

Why a new word, `LET`, when SQL has `WITH`? Because `WITH` belongs to one
statement. A `LET` belongs to the file, so the statements after it can read
it, and so can other files. You can still write `WITH` inside any query.

### 2. Writing better code

SQL tells you about mistakes late. A misspelt column fails when the job runs
at night. Some mistakes never fail. They give you wrong numbers.

`asql check` reads the whole project and finds these without running a query:

```
$ asql check
error: reports/Revenue.asql:1: there is no column named amount_cent. Did you mean amount_cents? (counted has id, customer_id, status, amount_cents, created_at)
error: reports/Paid.asql:2: status is a column of orders and also the constant reports.Paid.STATUS. Names ignore case, so the constant's value would be used for both. Rename the constant, or write the column as t.status.
```

The second one is the kind that never fails by itself. The query was
`WHERE status = STATUS`, which would have compared `'paid'` with `'paid'` and
returned every row.

ASQL can check this much because a `.asql` file is still SQL. This is the
reason it has no template language like Jinja. A template is not SQL until
something renders it, so nothing can check it before then. Here an ordinary
SQL parser reads each file, and from that ASQL works out the columns and types
of every query in the project.

Bad data is handled the same way, before it reaches anyone. The tests go at
the bottom of the file they test. These are from `examples/quickstart`:

```sql
EXPECT UNIQUE (ride_id);
EXPECT minutes > 0;
EXPECT station_id IN (SELECT id FROM stations);
```

`asql build` writes the new table next to the old one and runs the tests on
the new one. If a test fails, the old table stays where it is:

```
$ asql build
  FAILED   Rides            EXPECT station_id IN (SELECT id FROM stations): 1 row breaks it
  skipped  BusiestStations  needs Rides
  skipped  LongRides        not run
0 built, 1 failed, 2 skipped in bikes.sqlite (0.0 s)
Old tables were left as they were. Fix the problem, then run: asql build --changed
```

Two more rules come from the same idea. ASQL will not replace a table it did
not build, so a file called `orders.asql` can't overwrite your raw `orders`
table. And when a name could mean two things, ASQL stops and tells you
instead of picking one.

## Install

```bash
pip install git+https://github.com/VuongNM/asql
```

Python 3.9 or newer. SQLite needs nothing else. For the others:

```bash
pip install duckdb                  # DuckDB
pip install psycopg2-binary         # Postgres
pip install google-cloud-bigquery   # BigQuery
```

> `pip install asql` installs a different project that happens to own that
> name on PyPI. Use the command above.

## Try it

```bash
git clone https://github.com/VuongNM/asql && cd asql/examples/quickstart
```

```bash
sqlite3 bikes.sqlite < seed.sql
```

```bash
asql check
```

```bash
asql build
```

```
  built    Rides                  6 rows      6 ms  4 checks ok
  built    BusiestStations        3 rows      2 ms  1 check ok
  built    LongRides              2 rows      1 ms
3 built in bikes.sqlite (0.0 s)
```

The [tutorial](docs/tutorial.md) takes about ten minutes. It goes through this
project line by line and breaks a build on purpose.

## What else is in it

- `LET` with arguments, for a query you need with different values: [The language](docs/language.md)
- Views and incremental tables, and `--changed` to rebuild only what changed: [Building tables](docs/builds.md)
- Tables written on a schedule, `PERSIST orders DAILY AT 07:00`: [Schedules](docs/schedules.md)
- Column lineage, an interactive session, a formatter, a generated docs page and a small VS Code extension: [Commands](docs/commands.md)

## Databases

| | |
|---|---|
| SQLite, DuckDB, Postgres | Tested end to end. CI runs all three. |
| BigQuery | Has a connector, tested against a stand-in. Not yet proven on a live project. |
| Snowflake and others | `asql compile X --to snowflake` prints translated SQL. No connector. |

[Databases](docs/databases.md) has the details and what differs on each.

## If you know dbt

The shape is the same: files become tables, in dependency order, with tests.
The differences:

- No Jinja. A reference is a name (`FROM Orders`), where dbt has `{{ ref('orders') }}`.
- A `LET` with arguments does the job of a simple macro, in SQL.
- `asql check` knows your columns and types without running anything.
- Tests run on the new table before it replaces the old one.
- ASQL is far smaller. It has no packages, seeds, snapshots or hooks, and four
  databases where dbt has dozens.

## Documentation

- [Tutorial](docs/tutorial.md): a project in ten minutes
- [The language](docs/language.md): each statement and the lookup rules
- [Building tables](docs/builds.md): swaps, tests, incremental, `--changed`
- [Schedules](docs/schedules.md): `PERSIST` and `asql refresh`
- [Databases](docs/databases.md): SQLite, DuckDB, Postgres, BigQuery
- [Commands and settings](docs/commands.md): the CLI and `asql.toml`
- [Examples](examples): three projects you can run

## Status

Version 0.1, and young. Nobody has run it in a large production deployment
yet. CI runs the test suite against SQLite, DuckDB and a real Postgres.

Not done yet:

- BigQuery has not run a full build on a live project. There is no cap on
  bytes billed, and no support for partitioned or clustered tables.
- There is no Snowflake connector.
- Tables build one at a time.
- `DAILY` is the only schedule.
- A `.asql` file holds queries only. No `INSERT`, `UPDATE` or DDL of your own.
- Incremental tables add and replace rows and never delete them. Run `--full` for that.

## Speed

Measured on an Apple Silicon Mac (Python under Rosetta, so the Python parts
would be faster natively) with Postgres 16 on default settings.
`python3 bench/bench.py --pg URL` reproduces it. Give it a database you can
throw away: it drops every schema in the database it is pointed at.

Batch builds of 5 tables over 1,000,000 orders and 50,000 customers, in seconds:

| | SQLite | DuckDB | Postgres |
|---|---|---|---|
| The same SQL run by hand | 4.00 | 0.22 | 2.19 |
| First build | 4.10 | 0.24 | 1.86 |
| Rebuild all five tables | 4.28 | 0.25 | 3.52 |
| Rebuild all, with 6 checks | 5.13 | 0.29 | 3.59 |
| `--changed`, nothing to do | 0.00 | 0.02 | 0.00 |
| Orders: add 10,000 new rows (incremental) | 0.29 | 0.02 | 0.11 |
| Orders: rebuild all 1,010,000 rows | 0.35 | 0.16 | 1.83 |

On SQLite and DuckDB, ASQL adds a few percent over running the SQL by hand. On
Postgres a rebuild costs about 1.6 times as much, because ASQL empties and
refills the table to keep its views and grants. Adding 10,000 rows
incrementally is 17 times faster there than rebuilding the million.

The compiler and checker, on a generated project where each file has two
`LET`s, a constant, a join and a check:

| Files | Read | Check names | Check columns and types | Plan a build |
|---|---|---|---|---|
| 50 | 15 ms | 89 ms | 0.4 s | 0.1 s |
| 200 | 69 ms | 0.3 s | 1.5 s | 0.4 s |
| 800 | 0.3 s | 1.4 s | 5.8 s | 1.8 s |

## Working on ASQL

```bash
git clone https://github.com/VuongNM/asql && cd asql
```

```bash
pip install -e ".[test]"
```

(An editable install needs pip 21.3 or newer: `python3 -m pip install --upgrade pip`.)

```bash
python3 -m pytest -q
```

The Postgres tests need a server they may create and drop databases on. Point
`ASQL_TEST_PG` at an admin URL. They only run when it is set. The BigQuery
tests run on a stand-in unless you set `ASQL_TEST_BQ` to a project
([details](docs/databases.md#how-far-bigquery-has-been-tested)).

The code is about 5,000 lines in [`asql/`](asql). `lexer.py` and `parser.py`
read the files, `project.py` resolves names and compiles, `semantic.py` is the
checker, `build.py` and `engine.py` write tables.

Bug reports are welcome in the [issues](https://github.com/VuongNM/asql/issues),
above all SQL that the compiler gets wrong.

## License

[MIT](LICENSE)
