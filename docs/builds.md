# Building tables

`asql build` turns every file into a table named after its path, inputs first.
A file with only constants builds nothing.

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

On SQLite and DuckDB the table name is the whole path, dots included, so you
quote it when reading by hand:

```sql
SELECT * FROM "analytics.reports.TopCustomerByCountry";
```

Postgres and BigQuery name things differently. See [Databases](databases.md).

## What happens on a build

1. **The static check runs.** If it finds a problem, nothing is built.
2. For each file, ASQL builds the new table **beside** the old one.
3. It runs the file's `EXPECT` checks against the new table.
4. If they pass, the new table takes the old one's place in one transaction.
   If anything fails, the old table stays as it was. Views go through the same
   steps.
5. A failure stops the run. With `--keep-going`, ASQL still builds whatever
   does not read the failed table.

So a bad build costs you freshness, and readers keep getting yesterday's rows
until you fix it.

## ASQL only replaces what it built

Say you have a raw table `orders` and you add a file `orders.asql` that cleans
it. Building that file would overwrite your raw data with the cleaned copy.
ASQL refuses:

```
  FAILED   orders  a table named orders is already in the database, and asql did not make it, so it is left alone.
```

It knows what it built from its own bookkeeping table. Give the file another
name, or set `prefix = "clean_"` in `asql.toml`. If the table in the way really
is old output of this project, `asql build --adopt` takes it over.

## Data tests

```sql
EXPECT UNIQUE (order_id);
EXPECT NOT NULL (order_id, customer_id);
EXPECT ROWS >= 1;
EXPECT amount >= 0;                                           -- must hold for every row
EXPECT customer_id IN (SELECT customer_id FROM Customers);    -- can read other files and LETs
EXPECT COLUMNS (order_id INTEGER, amount REAL);               -- the contract: these columns, these types
```

Two things to know about the row form (`EXPECT amount >= 0`):

- A row where the condition is NULL passes, as it would in a SQL `CHECK`
  constraint. Add `EXPECT NOT NULL (amount)` if a missing amount is wrong too.
- When a check reads another file, as `Customers` above, ASQL builds that file
  first, even if the query itself never reads it.

`EXPECT` lines go after the final query. `asql build` runs them on each new
table before the swap. `asql test` runs them on their own, without building:

```
$ asql test
  ok    BusiestStations  ROWS >= 1
  ok    Rides            UNIQUE (ride_id)
  ok    Rides            NOT NULL (ride_id, station_id, day)
  ok    Rides            minutes > 0
  ok    Rides            station_id IN (SELECT id FROM stations)
5 checks, 0 failed
```

`EXPECT COLUMNS` lists the columns the result must have, in any order.
`asql check` compares both names and types, using the types it works out. At
build time only the names are compared against the real table. You can list
names without types.

## Tables, views, incremental

Put one `BUILD` line near the top of a file. Without one, the file is a table.

```sql
BUILD AS VIEW;
```

```sql
BUILD AS INCREMENTAL BY order_date;
```

An incremental build looks at the newest `order_date` already stored and adds
only rows newer than that.

```sql
BUILD AS INCREMENTAL BY order_date KEY order_id;
```

With a `KEY`, ASQL reads rows at or after the newest stored date and replaces
stored rows that share an `order_id`. Late corrections to today's rows land
without duplicates.

```
$ asql build
  built    staging.Events                13 rows     41 ms  6 merged  3 checks ok
```

Three limits. An incremental build does not see deletes, or edits to rows
older than the newest date; run `asql build --full` for those. If the file's
columns change, the build stops and tells you to run `--full`. And a row whose
`BY` column is NULL is only loaded by the first build, because NULL is not
newer than anything.

## Building less

```bash
asql build analytics.reports.TopCustomerByCountry
```

builds that file and what it reads.

```bash
asql build --changed
```

skips every file whose definition is the same as last time and whose inputs
were not rebuilt. After a failed run it picks up where the run stopped: the
table that failed is tried again, and so is everything that reads it.
`--changed` cannot see new rows in a real table, so use a plain `asql build`
for the daily data refresh.

## After a run

```
$ asql log
 run          | model           | status  | rows | ms | at                  | detail
--------------+-----------------+---------+------+----+---------------------+-------------------------------
 c85bb2ac3111 | Rides           | failed  | NULL |  6 | 2026-11-30T14:50:15 | EXPECT station_id IN (SELECT...
 c85bb2ac3111 | BusiestStations | skipped | NULL |  0 | 2026-11-30T14:50:15 | needs Rides
 c85bb2ac3111 | LongRides       | skipped | NULL |  0 | 2026-11-30T14:50:15 | not run
```

ASQL keeps two small tables of its own in your database: `_asql_state` (what
each table was last built from) and `_asql_runs` (the log above). The state is
kept per stored table, so two environments that share a database with
different prefixes do not confuse each other.

`asql build` exits with 1 when anything failed, so cron and CI notice.

## Options

| Option | Effect |
|---|---|
| `--changed` | Skip what is up to date |
| `--full` | Rebuild incremental tables from scratch |
| `--keep-going` | After a failure, still build what does not depend on it |
| `--retries N` | Try a failing table again, N times |
| `--no-test` | Skip the `EXPECT` checks |
| `--no-check` | Skip the static check |
| `--adopt` | Replace a table that is in the way and that ASQL did not build |
| `--cascade` | Postgres: when columns changed, also drop what is built on the table |
| `--view` | Build everything as views |
| `--sep __` | Join name parts with `__` instead of `.` (`core__backend__retail__Orders`) |
| `--dry-run [--to DIALECT]` | Print the SQL as one script and build nothing |
| `--env NAME` | Use the `[env.NAME]` section of `asql.toml` |

## Known limits

- Tables build one at a time.
- Types come from the parser's rules, which differ from the database's in small
  ways. A division Postgres returns as `numeric` may be reported as
  `DOUBLE PRECISION`.
