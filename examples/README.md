# Examples

Three projects, smallest first. `tests/test_examples.py` builds each one on
every test run, so they stay working.

| Folder | Database | Shows |
|---|---|---|
| [`quickstart`](quickstart) | SQLite | `LET`, `CONST`, reading a `LET` from another file, `EXPECT`. The [tutorial](../docs/tutorial.md) walks through it. |
| [`shop`](shop) | SQLite | Deep namespaces written as dots and as folders, `IMPORT`, a `LET` with arguments, a view, an incremental table, scheduled tables, a `prod` environment. |
| [`web_events`](web_events) | DuckDB | An incremental table that takes in a new day of events, a windowed metric written as a `LET` with an argument, one scheduled table. |

## quickstart

```bash
cd quickstart && sqlite3 bikes.sqlite < seed.sql
```

```bash
asql check && asql build
```

```bash
asql run LongRides --set LONG_RIDE=40
```

## shop

```bash
cd shop && sqlite3 shop.sqlite < seed.sql
```

```bash
asql ls
```

```
analytics.
  daily.
    Morning   (orders, revenue_per_customer)
      -> table analytics.daily.Morning.orders   daily at 07:00
      -> table analytics.daily.Morning.revenue_per_customer   daily at 07:30
  reports.
    RecentBigOrders   (SINCE, orders_since)
    TopCustomerByCountry   (MIN_REVENUE, revenue, ranked)
core.
  backend.
    retail.
      Customers   (customers)
      Orders   (orders, counted, big)
      RevenuePerCustomer   (orders, revenue_per_customer)
  config.
    Settings   (COUNTED_STATUSES, CENTS, BIG_ORDER)
```

Some commands to try:

```bash
asql build
```

```bash
asql lineage analytics.reports.TopCustomerByCountry revenue
```

```bash
asql schedule
```

```bash
asql refresh --dry-run --now "2026-12-01 07:10"
```

```bash
asql build --dry-run --to postgres
```

```bash
asql docs && open asql-docs.html
```

The last one writes a single HTML page with every table, its columns and
types, where each column comes from, and the dependency graph.

## web_events

Needs `pip install duckdb`.

```bash
cd web_events && python3 load.py seed.sql
```

```bash
asql build
```

```
  built    staging.Events                10 rows     60 ms  3 checks ok
  built    metrics.DailyActive            3 rows     38 ms  2 checks ok
  built    metrics.Signups.signups        3 rows     12 ms
  built    metrics.Signups                3 rows     20 ms  1 check ok
4 built in events.duckdb (0.1 s)
```

Now a fourth day of events arrives, and one of yesterday's rows gets corrected:

```bash
python3 load.py next_day.sql
```

```bash
asql build
```

```
  built    staging.Events                13 rows     37 ms  6 merged  3 checks ok
```

`staging.Events` is `INCREMENTAL BY day KEY event_id`, so ASQL reads only the
rows from the newest stored day onwards: three new events plus the three from
the day before, one of them corrected. The older days are not read again.
