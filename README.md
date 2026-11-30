# ASQL

[![tests](https://github.com/VuongNM/asql/actions/workflows/tests.yml/badge.svg)](https://github.com/VuongNM/asql/actions/workflows/tests.yml)

SQL where you can name things: queries, constants, and small functions. One
file is one table, and the file's path is the table's name.

ASQL compiles to plain SQL and runs on the database you already have. It
checks your columns before anything runs, and when it builds tables it keeps
the old one until the new one has passed its tests.

```sql
-- core.backend.retail.RevenuePerCustomer.asql
CONST MIN_AMOUNT INTEGER = 100;

LET orders AS
SELECT * FROM Orders.counted WHERE amount >= MIN_AMOUNT;

LET revenue_per_customer AS
SELECT c.customer_id, c.name, sum(o.amount) AS revenue
FROM Customers c
LEFT JOIN orders o ON o.customer_id = c.customer_id
GROUP BY c.customer_id, c.name;

SELECT * FROM revenue_per_customer ORDER BY revenue DESC;

EXPECT UNIQUE (customer_id);
EXPECT revenue >= 0;
```

`Orders.counted` is a `LET` inside the file next door. `Customers` is another
file in the same folder. You register nothing, and there is no template
language. It is SQL plus `LET`, `CONST`, `IMPORT`, `EXPECT`, and two statements
about storage.

A short page on the idea: **https://vuongnm.github.io/asql/**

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

The [tutorial](docs/tutorial.md) takes ten minutes and goes through this
project line by line, including what happens when a build fails.

## What you get

**A language that stays SQL.** `LET name AS <query>` names a query.
`LET f(a, b) AS <query>` gives it arguments. `CONST` holds a value. The
compiler turns them into one `WITH` query you can read and paste anywhere.
[The language](docs/language.md)

**Names from the file tree.** `core/backend/retail/Orders.asql` is
`core.backend.retail.Orders`. Any file can read it, or reach one `LET` inside
it with `core.backend.retail.Orders.counted`.

**Mistakes caught before the database sees them.**

```
$ asql check
error: BusiestStations.asql:3: there is no column named minuts in r. Did you mean minutes? (it has ride_id, bike_id, station_id, day, minutes, is_member)
```

`asql check` works out the columns and types of every `LET` and every file
from your `CREATE TABLE` statements. It runs no query.

**Builds that keep the old table until the new one is good.** `asql build`
writes each new table beside the old one, runs the `EXPECT` tests on it, and
swaps the two only if they pass. You also get incremental tables, views,
`--changed` to skip what is up to date, and a run log.
[Building tables](docs/builds.md)

**Schedules written next to the query.** `PERSIST orders DAILY AT 07:00` and
`PERSIST revenue AFTER orders DAILY AT 07:30`, with a rule for what to do when
an input did not arrive. [Schedules](docs/schedules.md)

**The tools around it.** Column lineage, an interactive session, a formatter
that only touches layout, a generated HTML docs page, and a small VS Code
extension.
[Commands](docs/commands.md)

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

- **BigQuery on a live project**, a cap on bytes billed, partitioned and clustered tables.
- **A Snowflake connector.**
- **Parallel builds.** Tables build one at a time.
- **Schedules other than daily.**
- **Statements other than queries.** No `INSERT`, `UPDATE` or DDL of your own in a `.asql` file.
- **Deletes in incremental tables.** They add and replace rows. Run `--full` to drop old ones.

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
