# Schedules

Some tables should be written once a morning, in the right order, and only
after their inputs have arrived. Usually that order lives in a cron file or a
scheduler, away from the queries, and nothing checks that the two agree.

In ASQL the schedule is a line in the file, next to the query it schedules.
ASQL already knows which table reads which, so it can check the times against
each other and hold a table back when its input is late.

```sql
-- analytics/daily/Morning.asql
IMPORT core.backend.retail AS retail;

LET orders AS
SELECT order_id, customer_id, amount FROM retail.Orders WHERE status <> 'cancelled';

LET revenue_per_customer AS
SELECT c.name, sum(o.amount) AS revenue
FROM retail.Customers c LEFT JOIN orders o ON o.customer_id = c.customer_id
GROUP BY c.name;

PERSIST orders DAILY AT 07:00;
PERSIST revenue_per_customer AFTER orders DAILY AT 07:30;
```

`PERSIST` goes at the end of a file. It stores one of the file's `LET`s as a
real table, named after the file plus the `LET`. The two lines above write
`analytics.daily.Morning.orders` and
`analytics.daily.Morning.revenue_per_customer`.

## The forms

| Line | When the table is written |
|---|---|
| `PERSIST x` | Only by `asql build`. No schedule. |
| `PERSIST x DAILY` | Once a day, at the first refresh after midnight. |
| `PERSIST x DAILY AT 07:30` | From 07:30 each day. `AT 7` and `AT 7:30pm` work too. |
| `PERSIST x AFTER a AND b DAILY` | As soon as `a` and `b` are both newer than `x`. |
| `PERSIST x AFTER a AND b DAILY AT 07:30` | From 07:30, and only if `a` and `b` were refreshed that day. |

`AFTER` takes other persisted `LET`s or whole files (`AFTER retail.Orders`).
The `;` after a `PERSIST` line is optional.

## Running it

`asql refresh` writes the tables that are due and leaves the others alone:

```
$ asql refresh
  built    analytics.daily.Morning.orders                      7 rows      5 ms
  fresh    analytics.daily.Morning.revenue_per_customer  written 2026-12-02 07:36
1 written, 1 fresh in shop.sqlite
```

ASQL has no background service of its own. A service is one more thing to
keep alive, and most servers already have cron. So something has to call
`asql refresh` every few minutes. Either cron:

```
*/5 * * * * cd /path/to/project && asql refresh
```

or one process that you keep running:

```bash
asql refresh --watch
```

Calling it often is cheap. A refresh with nothing due reads ASQL's own state
table and writes nothing.

`asql schedule` lists the scheduled tables and where each one stands:

```
$ asql schedule
As of 2026-12-01 09:05:
 table                                        | when           | after                          | last written     | state | why                      | if stale
----------------------------------------------+----------------+--------------------------------+------------------+-------+--------------------------+----------
 analytics.daily.Morning.orders               | daily at 07:00 |                                | 2026-12-01 09:05 | fresh | written 2026-12-01 09:05 | fail
 analytics.daily.Morning.revenue_per_customer | daily at 07:30 | analytics.daily.Morning.orders | 2026-12-01 09:05 | fresh | written 2026-12-01 09:05 | fail
```

## Trying a time

To see what a refresh would do at some moment, without writing anything:

```
$ asql refresh --dry-run --now "2026-12-02 07:10"
  due      analytics.daily.Morning.orders                due since 2026-12-02 07:00
  fresh    analytics.daily.Morning.revenue_per_customer  written 2026-12-01 09:05
1 would be written, 1 fresh in shop.sqlite
```

At 07:10 `orders` is due and `revenue_per_customer` has to wait until 07:30.

`--now` is for trying things out. Without `--dry-run` it stamps what it writes
with that moment, so a date in the future leaves the tables "fresh" until that
date arrives. `--watch` takes neither flag.

## How refresh decides

If the machine was off at 07:00, the next refresh writes the table. "Daily at
07:00" means from 07:00 on, once that day.

Times are the machine's local time. To pin them, set a time zone in
`asql.toml`:

```toml
timezone = "Asia/Ho_Chi_Minh"
```

`asql check` rejects an order that cannot work. Here `orders` was moved to
08:00, after the table that waits for it:

```
$ asql check
error: analytics/daily/Morning.asql:28: revenue_per_customer is refreshed at 07:30, but it comes after analytics.daily.Morning.orders, which is refreshed later, at 08:00. Move one of the times.
```

`asql build` does not look at the schedule. It writes every table now. To
write one scheduled table and what it reads, name it:

```bash
asql build analytics.daily.Morning.orders
```

## Reading a persisted table

Other files read it by its path, like any file:

```sql
SELECT * FROM analytics.daily.Morning.orders;
```

During a build they read the stored table, and so do later statements in
`Morning.asql` itself. `asql run` and `asql shell` do not need the table to
exist. They compute the `LET` in the query.

A file that only persists `LET`s gets no table of its own. `Morning.asql`
above writes two tables and there is no `analytics.daily.Morning`. End the
file with a query if you want that one too.

## When an input did not arrive

A table is stale when its time has come but something it waits for was not
refreshed that day. It waits for everything in its `AFTER`, and for every
scheduled table its query reads.

An input that has a time of its own must be written at or after that time. If
`orders` is due at 07:00 and someone built it by hand at 01:00, that does not
count as today's 07:00 run.

In the output below, the table that `orders` reads has gone missing, so
`orders` fails, and `revenue_per_customer` is stale:

```
$ asql refresh
  FAILED   analytics.daily.Morning.orders                the database rejected the statement: no such table: core.backend.retail.Orders
  STALE    analytics.daily.Morning.revenue_per_customer  analytics.daily.Morning.orders (last written 2026-12-01 09:08) was not refreshed on 2026-12-02. Not written; the old table is still there.
1 stale, 1 failed in shop.sqlite
A failed table keeps its old rows and is tried again on the next refresh.
```

By default a stale table is not written. It keeps yesterday's rows, and the
command exits with 1 so that cron or CI tells you. The other choice would be
to compute today's revenue from yesterday's orders. That table would look
current and be wrong, which is harder to notice than a table that is plainly a
day old.

Some tables are better written anyway. `ON STALE` at the end of a `PERSIST`
line picks what happens:

| Option | Is the table written? | What you see | Exit code |
|---|---|---|---|
| `ON STALE FAIL` (the default) | No. It keeps yesterday's rows. | A `STALE` line, and a `stale` row in `asql log` | 1 |
| `ON STALE WARN` | Yes, from the old input | A `WARNING` line naming the old input, and the same note in `asql log` | 0 |
| `ON STALE IGNORE` | Yes, from the old input | Nothing | 0 |

```sql
PERSIST revenue_per_customer AFTER orders DAILY AT 07:30 ON STALE FAIL;
PERSIST dashboard_numbers    AFTER orders DAILY AT 08:00 ON STALE WARN;
PERSIST scratch_copy         AFTER orders DAILY AT 08:00 ON STALE IGNORE;
```

The same morning with `ON STALE WARN` on `revenue_per_customer`:

```
$ asql refresh
  FAILED   analytics.daily.Morning.orders                the database rejected the statement: no such table: core.backend.retail.Orders
  WARNING  analytics.daily.Morning.revenue_per_customer  analytics.daily.Morning.orders (last written 2026-12-01 09:08) was not refreshed on 2026-12-02. Written anyway (ON STALE WARN).
  built    analytics.daily.Morning.revenue_per_customer        5 rows      5 ms  old input: analytics.daily.Morning.orders (last written 2026-12-01 09:08) was not refreshed on 2026-12-02
1 written, 1 from an old input, 1 failed in shop.sqlite
```

With `FAIL`, every later refresh tries again, so the table is written as soon
as its input shows up.

`on_stale = "warn"` (or `"ignore"`) in `asql.toml` changes the default for the
whole project. An option on the line itself wins over that.

## Limits

`DAILY` is the only interval.

An input with no schedule, such as a plain file, is only waited for if you
name it in `AFTER`. A real table cannot be named there, because ASQL does not
know when someone loaded it.

`EXPECT` and `BUILD` apply to a file's own table. They do not apply to its
persisted `LET`s.
