# Building tables

`asql build` writes the result of each file to the database, as a table named
after the file. A file is built after the files it reads. A file with only
constants has no table.

```
$ asql build
  built    core.backend.retail.Orders                          8 rows      6 ms  5 checks ok
  built    analytics.daily.Morning.orders                      7 rows      1 ms
  built    core.backend.retail.Customers                       5 rows      2 ms  1 check ok
  built    analytics.daily.Morning.revenue_per_customer        5 rows      2 ms
  built    analytics.reports.RecentBigOrders                   4 rows      1 ms
  built    core.backend.retail.RevenuePerCustomer              5 rows      3 ms  2 checks ok
  built    analytics.reports.TopCustomerByCountry              2 rows      1 ms  view
7 built in shop.sqlite (0.0 s)
```

On SQLite and DuckDB the table name is the whole path with its dots, so you
quote it when you read it by hand:

```sql
SELECT * FROM "analytics.reports.TopCustomerByCountry";
```

Postgres and BigQuery name tables differently. See [Databases](databases.md).

## What a build does to one table

People and dashboards read these tables while you rebuild them. They should
never see a table that is half written, or one whose new rows are wrong. So
ASQL does not write into the table they are reading:

1. It checks the whole project first, the same check as `asql check`. If that
   finds a problem, nothing is built.
2. It writes the new rows to a spare table next to the old one.
3. It runs the file's `EXPECT` tests on the spare table.
4. If they pass, the spare takes the old table's place in one transaction. If
   one fails, ASQL drops the spare and the old table stays as it was.

Views go through the same steps.

Here a trip in the raw data points at a station that does not exist, and
`Rides` has a test for that:

```
$ asql build
  FAILED   Rides            EXPECT station_id IN (SELECT id FROM stations): 1 row breaks it
  skipped  BusiestStations  needs Rides
  skipped  LongRides        not run
0 built, 1 failed, 2 skipped in bikes.sqlite (0.0 s)
Old tables were left as they were. Fix the problem, then run: asql build --changed
```

`Rides` still has the rows from the last good build, so whoever reads it gets
yesterday's numbers until you fix the data.

A failure stops the run. `--keep-going` carries on with the tables that do not
read the failed one:

```
$ asql build --keep-going
  FAILED   Rides            EXPECT station_id IN (SELECT id FROM stations): 1 row breaks it
  skipped  BusiestStations  needs Rides
  built    LongRides              1 row       2 ms
1 built, 1 failed, 1 skipped in bikes.sqlite (0.0 s)
```

`LongRides` was built because it does not read the table `Rides`. It reads
`Rides.long_rides`, a `LET` inside that file, and a `LET` from another file is
compiled into the query that uses it.

## ASQL only replaces what it built

Say the database has a raw table `trips`, and you add a file `trips.asql` that
cleans it. A table is named after its file, so building that file would put
the cleaned rows where your raw data is. ASQL refuses:

```
$ asql build
  FAILED   trips            a table named trips is already in the database, and asql did not make it, so it is left alone. Rename the file or set a prefix in asql.toml. If it really is this file's old output, run the build once with --adopt.
```

ASQL keeps a list of the tables it has built (`_asql_state`, in your
database). A table that is not on the list is someone else's. Give the file
another name, or set `prefix = "clean_"` in `asql.toml`. If the table in the
way really is old output of this project, for example a table copied in from
another database, `asql build --adopt` takes it over.

## Data tests

A test goes at the bottom of the file it tests. It sits next to the query it
guards, and it runs on every build, before the swap.

```sql
EXPECT UNIQUE (order_id);
EXPECT NOT NULL (order_id, customer_id);
EXPECT ROWS >= 1;
EXPECT amount >= 0;                                           -- must hold for every row
EXPECT customer_id IN (SELECT customer_id FROM Customers);    -- can read other files and LETs
EXPECT COLUMNS (order_id INTEGER, amount REAL);               -- these columns, with these types
```

### A condition on every row

`EXPECT amount >= 0` must hold for every row. A row where the condition is
NULL passes, the same as in a SQL `CHECK` constraint. In this build one ride
has no `minutes`, and `EXPECT minutes > 0` lets it through:

```
$ asql build Rides
  built    Rides        6 rows      7 ms  4 checks ok
```

If a missing value is wrong too, say so with a second test:

```sql
EXPECT NOT NULL (minutes);
```

```
$ asql build Rides
  FAILED   Rides  EXPECT NOT NULL (minutes): 1 row breaks it
```

### A test that reads another file

`EXPECT customer_id IN (SELECT customer_id FROM Customers)` reads the table
`Customers`. ASQL builds `Customers` first, even when the file's own query
never reads it. Otherwise the test would compare today's orders with
yesterday's customers.

### The columns a file promises

`EXPECT COLUMNS` lists the columns the result must have, in any order. Other
files and dashboards depend on those names, and this line makes the build fail
when one goes missing. `asql check` compares names and types, using the types
it works out from the query. At build time ASQL compares only the names with
the real table. You can leave the types off.

### Running the tests alone

`asql test` runs the tests on the tables that are in the database now, and
builds nothing:

```
$ asql test
  ok    BusiestStations  ROWS >= 1
  ok    Rides            UNIQUE (ride_id)
  ok    Rides            NOT NULL (ride_id, station_id, day)
  ok    Rides            minutes > 0
  ok    Rides            station_id IN (SELECT id FROM stations)
5 checks, 0 failed
```

## Tables, views, incremental

A file is stored as a table unless a `BUILD` line near its top says otherwise.

### Views

```sql
-- Members.asql
BUILD AS VIEW;

SELECT * FROM Rides WHERE is_member;
```

```
$ asql build Members
  built    Rides          6 rows      8 ms  4 checks ok
  built    Members        3 rows      0 ms  view
```

A view stores no rows. Use one for a file that is cheap to compute and should
always match the table under it.

### Incremental tables

Rebuilding a big table every day to add one day of rows is a waste. An
incremental file adds only what is new:

```sql
BUILD AS INCREMENTAL BY day;
```

ASQL looks at the newest `day` already in the table and adds the rows that
are newer.

Rows that arrive late or get corrected need one more word:

```sql
-- staging/Events.asql
BUILD AS INCREMENTAL BY day KEY event_id;
```

With a `KEY`, ASQL reads the rows at or after the newest stored day, and a row
that has the same `event_id` as a stored row replaces it. In
[`examples/web_events`](../examples/web_events) a fourth day of events
arrives, three of them, and one of yesterday's three events is corrected:

```
$ asql build
  built    staging.Events                13 rows     35 ms  6 merged  3 checks ok
```

ASQL read six rows, yesterday's and today's, and left the older days alone.
The table went from 10 rows to 13 because three of the six replaced rows that
were already there.

An incremental build cannot see everything:

- A row deleted from the source stays in the table, and so does an edit to a
  row older than the newest day. `asql build --full` rebuilds the table from
  nothing.
- If the file's columns change, the build stops and tells you to run `--full`.
  New columns cannot be added to rows that are already stored.
- A row whose `BY` column is NULL is only loaded by the first build, because
  NULL is not newer than anything.

## Building less

Name a file to build it and the files it reads:

```
$ asql build BusiestStations
  built    Rides                  6 rows      8 ms  4 checks ok
  built    BusiestStations        3 rows      2 ms  1 check ok
2 built in bikes.sqlite (0.0 s)
```

`--changed` skips a file when its definition is the same as last time and
none of its inputs was rebuilt:

```
$ asql build --changed
  current  Rides
  current  BusiestStations
  current  LongRides
0 built, 3 up to date in bikes.sqlite (0.0 s)
```

After a failed run it picks up where the run stopped. The table that failed is
tried again, and so is everything that reads it.

`--changed` compares definitions, and it does not look at data. New rows in a
raw table do not make anything "changed". Use it while you are editing files,
and a plain `asql build` for the daily refresh.

## After a run

```
$ asql log
 run          | model           | status  | rows | ms | at                  | detail
--------------+-----------------+---------+------+----+---------------------+--------------------------------------------------------------
 f73b9eca9e01 | Rides           | failed  | NULL |  6 | 2026-12-01T09:07:48 | EXPECT station_id IN (SELECT id FROM stations): 1 row bre...
 f73b9eca9e01 | BusiestStations | skipped | NULL |  0 | 2026-12-01T09:07:48 | needs Rides
 f73b9eca9e01 | LongRides       | built   |    1 |  2 | 2026-12-01T09:07:48 |
```

ASQL keeps two small tables of its own in your database. `_asql_runs` is the
log above. `_asql_state` records what each table was last built from, which is
how `--changed` knows what is current and how ASQL knows which tables are its
own. The state is kept per stored table, so two environments can share a
database under different prefixes.

`asql build` exits with 1 when anything failed, so cron and CI notice.

## Seeing the SQL without running it

```
$ asql build --dry-run LongRides
DROP TABLE IF EXISTS "LongRides";
CREATE TABLE "LongRides" AS
WITH
  Rides__rides AS (
  ...
```

`--dry-run` prints the build as one script and does not connect. Add
`--to snowflake` (or another dialect) to have it translated.

## Options

| Option | Effect |
|---|---|
| `--changed` | Skip what is up to date |
| `--full` | Rebuild incremental tables from scratch |
| `--keep-going` | After a failure, still build what does not depend on it |
| `--retries N` | Try a failing table again, N times |
| `--no-test` | Skip the `EXPECT` tests |
| `--no-check` | Skip the check of the whole project |
| `--adopt` | Replace a table that is in the way and that ASQL did not build |
| `--cascade` | Postgres: when columns changed, also drop what is built on the table |
| `--view` | Build everything as views |
| `--sep __` | Join name parts with `__` instead of `.` (`core__backend__retail__Orders`) |
| `--dry-run [--to DIALECT]` | Print the SQL as one script and build nothing |
| `--env NAME` | Use the `[env.NAME]` section of `asql.toml` |

## Known limits

Tables build one at a time.

`asql check` works out types with the SQL parser's rules, and they differ from
the database's in small ways. A division that Postgres returns as `numeric`
may be reported as `DOUBLE PRECISION`.
