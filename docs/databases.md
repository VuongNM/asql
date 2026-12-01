# Databases

| Database | Status | Install |
|---|---|---|
| SQLite | Tested end to end | nothing, Python includes it |
| DuckDB | Tested end to end | `pip install duckdb` |
| Postgres | Tested end to end (Postgres 16) | `pip install psycopg2-binary` |
| BigQuery | Connector written and tested against a stand-in. Not yet proven on a live project. | `pip install google-cloud-bigquery` |
| Anything else sqlglot knows | Print-only: `asql compile X --to snowflake` | |

You write a project in the dialect of its own database, because ASQL passes
your SQL through as you wrote it. It picks the dialect from the `db` setting.

The examples on this page use a project of two files:

```sql
-- shop/Orders.asql
SELECT id AS order_id, customer_id, status, amount_cents / 100.0 AS amount
FROM orders
WHERE status <> 'cancelled';
```

```sql
-- reports/Revenue.asql
SELECT customer_id, sum(amount) AS revenue
FROM shop.Orders
GROUP BY customer_id;
```

## SQLite

```toml
db = "shop.sqlite"
```

SQLite has no schemas, so a table is named after the whole path, dots
included. You quote it when you read it by hand:

```sql
SELECT * FROM "shop.Orders";
```

If you would rather not quote, set `sep = "__"` and the table is
`shop__Orders`.

## DuckDB

```toml
db = "warehouse.duckdb"
```

Tables are named as on SQLite. ASQL takes a file ending in `.duckdb` or `.ddb`
to be DuckDB. For any other file name, add `engine = "duckdb"`.

## Postgres

```toml
db = "postgresql://etl:${PGPASSWORD}@db.internal:5432/warehouse"
```

ASQL reads `${PGPASSWORD}` from the environment, so the password stays out of
the file. ASQL does not print it either. Where it names the database, the
password shows as `***`.

### A namespace becomes a schema

Postgres has schemas, and a namespace maps onto one. ASQL creates the schemas
it needs.

```
$ asql build
  built    shop.Orders            3 rows      4 ms
  built    reports.Revenue        2 rows      2 ms
```

```
 Schema  |    Name     | Type
---------+-------------+-------
 public  | _asql_runs  | table
 public  | _asql_state | table
 public  | orders      | table
 reports | Revenue     | table
 shop    | Orders      | table
```

```sql
SELECT * FROM shop."Orders";
```

If you want everything in one schema, set `layout = "flat"`. With
`sep = "__"` the names are lower-case and need no quotes:

```
 Schema |       Name       | Type
--------+------------------+-------
 public | reports__revenue | table
 public | shop__orders     | table
```

### A rebuild keeps views and grants

In Postgres a view or a grant belongs to the table it was made on. Drop the
table and they go with it. So when the columns are the same as last time, ASQL
does not replace the table. It empties and refills it in one transaction.

Here someone made a view by hand on `shop."Orders"`, and it is still there
after a build:

```sql
CREATE VIEW big_orders AS SELECT * FROM shop."Orders" WHERE amount >= 1000;
```

```
$ asql build
  built    shop.Orders            3 rows      6 ms
  built    reports.Revenue        2 rows      3 ms
```

```sql
SELECT count(*) FROM big_orders;   -- 2
```

This writes the rows twice, so a rebuild costs about 1.6 times a plain
`CREATE TABLE AS` (the numbers are in the [README](../README.md#speed)). A
view that ASQL builds is replaced in place for the same reason.

### When the columns change

A table whose columns changed has to be replaced, and Postgres will not drop a
table that something is built on. Say `shop/Orders.asql` loses its `status`
column while `big_orders` still exists:

```
$ asql build
  FAILED   shop.Orders      shop.Orders can't be replaced because other things in the database are built on it and its columns changed. Run again with --cascade to drop them too (models that read it are rebuilt in the same run). Database said: cannot drop table shop."Orders" because other objects depend on it (DETAIL:  view big_orders depends on table shop."Orders")
  skipped  reports.Revenue  needs shop.Orders
```

ASQL stops because the only way forward destroys something it did not make.
`asql build --cascade` goes ahead. Tables that ASQL manages are rebuilt in the
same run. A view you made by hand, like `big_orders`, is gone and you have to
create it again.

### Smaller differences

Postgres limits a name to 63 bytes. ASQL shortens the step names inside a
query by itself. A schema or table name that is too long is an error before
anything runs.

Real tables in other schemas, such as `raw.events`, are checked and traced
like any other table.

## BigQuery

```toml
db = "bigquery://my-project/analytics"
```

`analytics` is the dataset. Tables are written there, and a table you name
without a dataset is looked up there. Leave the project out
(`bigquery:///analytics`) to use the one you are signed in to.

Sign in once with `gcloud auth application-default login`. For a service
account key, add `?credentials=/path/key.json`. To pin the region, add
`?location=EU`.

Your files are read as BigQuery SQL: `` `backticks` `` around names,
`"double quotes"` and `'it\'s'` for text, `#` for a comment.

### Names

BigQuery does not allow a dot inside a table name, so the parts of the path
are joined with `__`:

```
$ asql build --dry-run
DROP TABLE IF EXISTS `shop__Orders`;
CREATE TABLE `shop__Orders` AS
SELECT id AS order_id, customer_id, status, amount_cents / 100.0 AS amount
FROM orders
WHERE status <> 'cancelled';

DROP TABLE IF EXISTS `reports__Revenue`;
CREATE TABLE `reports__Revenue` AS
SELECT customer_id, sum(amount) AS revenue
FROM `shop__Orders` AS Orders
GROUP BY customer_id;
```

Set `sep = "_"` for a single underscore. With `layout = "schema"` each
namespace gets a dataset of its own, and ASQL creates the datasets:

```
CREATE TABLE `shop`.`Orders` AS
CREATE TABLE `reports`.`Revenue` AS
```

(`--dry-run` prints a simple script. A real build goes through the steps
below.)

### How a table is replaced

BigQuery has no transaction around `CREATE` and `DROP`, so ASQL cannot swap
two tables the way it does elsewhere. It writes the new rows to `Orders__new`,
runs the `EXPECT` tests there, and puts the result in place with one
`CREATE OR REPLACE TABLE ... COPY` statement. Until that statement, readers
see the old table. Google does not bill a copy as a query, but on a large
table it takes a while.

An incremental table goes the same way. ASQL stages the new rows, applies them
to a clone of the table, tests the clone and swaps it in. When there is
nothing new it does not touch the table.

### Smaller differences

BigQuery wants every table inside a view to carry its dataset. ASQL adds
yours to any table in a view that has none.

`asql check` gets column lists from dry runs, which read no data and cost
nothing. For real tables in other datasets (`raw.events`) it reads the column
list of every dataset in your dataset's region, or only your own dataset if
it has no permission for that. With `schema = "tables.sql"` it does not
connect at all.

### Cost

Every build runs ordinary queries on your BigQuery bill. `asql build
--changed` skips tables that are up to date, and `asql build --dry-run` prints
the SQL without connecting. There is no cap on bytes billed yet, and no
support for partitioned or clustered tables.

### How far BigQuery has been tested

The BigQuery tests run on a stand-in (`tests/fake_bigquery.py`). It executes
the statements on DuckDB and refuses what BigQuery refuses: transactions
around DDL, unqualified tables in views, `CREATE OR REPLACE ... CLONE`, and
so on. The connector has signed in to a real project, created a dataset and
created tables there. It has not completed a full build on a real project.

To run the same tests on the real thing:

```bash
ASQL_TEST_BQ=my-project python3 -m pytest tests/test_bigquery.py
```

This creates datasets named `asql_t_...` in the project and deletes them
afterwards. The project needs billing turned on. Without it BigQuery refuses
`INSERT`, `UPDATE` and `DELETE`, and both incremental builds and ASQL's own
run log use those. If you try it, please open an issue and say what happened.

## Environments

One project often has to run against several databases: a file on your
laptop, the warehouse in production. Put each in a section of `asql.toml`:

```toml
db = "dev.sqlite"
schema = "seed.sql"

[env.prod]
db = "postgresql://etl:${PGPASSWORD}@db.internal/warehouse"
prefix = "prod_"
```

`asql build --env prod` takes the top-level settings and puts the `[env.prod]`
section on top of them. The full list of settings is in
[Commands](commands.md#asqltoml).

## Printing SQL for a database with no connector

```
$ asql compile reports.Revenue --to snowflake
WITH shop__Orders AS (
  SELECT
    id AS order_id,
    customer_id,
    status,
    amount_cents / NULLIF(100.0, 0) AS amount
  FROM orders
  WHERE
    status <> 'cancelled'
)
SELECT
  customer_id,
  SUM(amount) AS revenue
FROM shop__Orders AS Orders
GROUP BY
  customer_id;
```

```bash
asql build --dry-run --to snowflake > build.sql
```

[sqlglot](https://github.com/tobymao/sqlglot) does the translation. ASQL has
not run the result on that database, so read it before you trust it. In the
output above, for example, the division got a `NULLIF`: the project was
written for SQLite, where dividing by zero gives NULL, and on Snowflake it is
an error.
