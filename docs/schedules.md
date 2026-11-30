# Schedules

Some tables should be written once a morning, in order, and only when their
inputs arrived. `PERSIST` says that in the file itself.

`PERSIST` goes at the end of a file and stores one of its `LET` variables as a
real table. The table is named after the file plus the variable:

```sql
-- analytics/daily/Morning.asql
IMPORT core.backend.retail AS retail;

LET orders AS
SELECT order_id, customer_id, amount FROM retail.Orders WHERE status <> 'cancelled';

LET revenue_per_customer AS
SELECT c.name, sum(o.amount) AS revenue
FROM retail.Customers c LEFT JOIN orders o ON o.customer_id = c.customer_id
GROUP BY c.name;

PERSIST orders DAILY AT 07:00                              -- analytics.daily.Morning.orders
PERSIST revenue_per_customer AFTER orders DAILY AT 07:30   -- analytics.daily.Morning.revenue_per_customer
```

The `;` between `PERSIST` lines is optional.

## The forms

| Line | When the table is written |
|---|---|
| `PERSIST x` | Only by `asql build`. No schedule. |
| `PERSIST x DAILY` | Once a day, at the first refresh after midnight. |
| `PERSIST x DAILY AT 07:30` | From 07:30 each day. `AT 7` and `AT 7:30pm` work too. |
| `PERSIST x AFTER a AND b DAILY` | As soon as `a` and `b` are both newer than `x`. |
| `PERSIST x AFTER a AND b DAILY AT 07:30` | From 07:30, and only if `a` and `b` were refreshed that day. |

`AFTER` takes other persisted variables or whole files (`AFTER retail.Orders`).

## Running it

`asql refresh` writes what is due and nothing else. ASQL has no daemon of its
own, so something has to call it. Either put it in cron:

```
*/5 * * * * cd /path/to/project && asql refresh
```

or keep one process running:

```bash
asql refresh --watch
```

```
$ asql refresh
  built    analytics.daily.Morning.orders                      7 rows      4 ms
  fresh    analytics.daily.Morning.revenue_per_customer  written 2026-11-30 07:30
1 written, 1 fresh in shop.sqlite
```

`asql schedule` lists each scheduled table: when it is due, when it was last
written, and its state.

Things worth knowing:

- **A missed run is caught up.** If the machine was off at 07:00, the next refresh writes the table.
- **`asql build` ignores the schedule** and writes everything now. Name one table to write it and what it reads: `asql build analytics.daily.Morning.orders`.
- **Times are the machine's local time.** Set `timezone = "Asia/Ho_Chi_Minh"` in `asql.toml` to pin them.
- **`asql check` rejects an impossible order**, such as a table due at 07:30 that reads one due at 08:00.
- **A file that only persists variables gets no table of its own.** End it with a query if you want one too.
- **Other files read a persisted table by its path**: `FROM analytics.daily.Morning.orders`.
- **During a build, a persisted variable is read from its table**, also by later statements in the same file. `asql run` and the session still compute it inline.

To see what a refresh would do at some moment without writing anything:

```bash
asql refresh --dry-run --now "2026-12-01 07:45"
```

`--now` is for trying things out. Without `--dry-run` it stamps what it writes
with that moment, so a date in the future leaves the tables "fresh" until that
date arrives. `--watch` takes neither flag.

## When an input did not arrive

A table is **stale** when its time has come but something it waits for was not
refreshed that day. It waits for everything in `AFTER`, plus every scheduled
table its query reads. An input with a time of its own has to be written at or
after that time: a manual build at 01:00 does not stand in for the 07:00 run
that failed.

`ON STALE` at the end of a `PERSIST` line says what to do then:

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

```
$ asql refresh
  FAILED   analytics.daily.Morning.orders                the database rejected the statement: no such table: core.backend.retail.Orders
  STALE    analytics.daily.Morning.revenue_per_customer  analytics.daily.Morning.orders (last written
           2026-12-01 07:05) was not refreshed on 2026-12-02. Not written; the old table is still there.
```

With `FAIL`, every later refresh tries again, so the table is written as soon
as the input shows up.

`on_stale = "warn"` (or `"ignore"`) in `asql.toml` changes the default for the
whole project. A line's own option wins over the project default.

## Limits

- `DAILY` is the only interval.
- An input with no schedule (a plain file, a real table) is only watched if you
  name it in `AFTER`. A real table cannot be named there, because ASQL does not
  know when someone loaded it.
- `EXPECT` and `BUILD` apply to a file's own table, not to its persisted variables.
