# Databases

| Database | Status | Install |
|---|---|---|
| SQLite | Tested end to end | nothing, Python includes it |
| DuckDB | Tested end to end | `pip install duckdb` |
| Postgres | Tested end to end (Postgres 16) | `pip install psycopg2-binary` |
| BigQuery | Connector written and tested against a stand-in. **Not yet proven on a live project.** | `pip install google-cloud-bigquery` |
| Anything else sqlglot knows | Print-only: `asql compile X --to snowflake` | |

You write each project in the dialect of its own database. ASQL picks the
dialect from the `db` setting.

## SQLite

```toml
db = "shop.sqlite"
```

A table is named after the whole path, dots included: `"core.backend.retail.Orders"`.
Pass `--sep __` (or set `sep = "__"`) if you would rather not quote names.

## DuckDB

```toml
db = "warehouse.duckdb"
```

Same naming as SQLite. ASQL treats a file ending in `.duckdb` or `.ddb` as
DuckDB; for any other file name add `engine = "duckdb"`.

## Postgres

```toml
db = "postgresql://etl:${PGPASSWORD}@db.internal:5432/warehouse"
```

ASQL reads `${NAME}` from the environment, so the password stays out of the
file. It never prints it either.

What is different on Postgres:

- **A namespace becomes a schema.** `core.backend.retail.Orders` is stored as
  `"core.backend.retail"."Orders"`. ASQL creates schemas as needed. Set
  `layout = "flat"` for one table name instead; with `sep = "__"` the name is
  lower-case (`core__backend__retail__orders`) and needs no quotes.
- **A rebuild keeps views and grants.** In Postgres those belong to the table
  itself, so when the columns are unchanged ASQL empties and refills the
  existing table in one transaction instead of replacing it. That writes the
  rows twice, and a rebuild costs about 1.6 times a plain `CREATE TABLE AS`
  (see the numbers in the [README](../README.md#speed)).
- **A view is replaced in place** when its columns are unchanged, so views
  built on it survive too.
- **If the columns changed and something else is built on the table**, the
  build stops and says so. `--cascade` drops those things too. Tables that ASQL
  manages are rebuilt in the same run, but views you made by hand are gone.
- **Names are limited to 63 bytes.** ASQL shortens step names inside a query by
  itself. A schema or table name that is too long is an error before anything runs.
- **Real tables in other schemas** (`raw.events`) are checked and traced like any other.

## BigQuery

```toml
db = "bigquery://my-project/analytics"
```

`analytics` is the dataset. Tables go there, and a table written without a
dataset is looked up there. Leave the project out (`bigquery:///analytics`) to
use the one you are signed in to.

Sign in once with `gcloud auth application-default login`. For a service
account key, add `?credentials=/path/key.json`. To pin the region, add
`?location=EU`.

Your files are then read as BigQuery SQL: `` `backticks` `` around names,
`"double quotes"` and `'it\'s'` for text, `#` for a comment.

What is different on BigQuery:

- **Names have no dots**, because BigQuery does not allow one inside a name.
  `core.backend.retail.Orders` is stored as `` `core__backend__retail__Orders` ``
  in your dataset. Set `sep = "_"` for a single underscore.
- **Or one dataset per namespace.** With `layout = "schema"` the same file is
  stored as `` `core__backend__retail`.`Orders` ``. ASQL creates datasets as needed.
- **A table is replaced in one statement.** BigQuery has no transaction around
  `CREATE` and `DROP`, so ASQL writes the new rows to `Orders__new`, runs the
  `EXPECT` checks there, and puts it in place with one
  `CREATE OR REPLACE TABLE ... COPY`. Until that statement, readers see the
  old table. Google does not bill a copy as a query, but it takes longer on a
  large table.
- **Incremental tables** stage the new rows, apply them to a clone of the
  table, check the clone, and swap it in the same way. When there is nothing
  new, ASQL does not touch the table.
- **Views get full names.** BigQuery wants every table inside a view to carry
  its dataset, so ASQL adds yours to any table that has none.
- **Column lists cost nothing.** They come from dry runs, which read no data.
- **Real tables in other datasets** (`raw.events`) are checked and traced.
  `asql check` reads the column list of every dataset in your dataset's
  region, or only your own dataset if it lacks permission for that. With
  `schema = "tables.sql"` it does not connect at all.

Every build runs ordinary queries on your BigQuery bill. `asql build --changed`
skips tables that are up to date, and `asql build --dry-run` prints the SQL
without connecting. There is no cap on bytes billed yet, and no support for
partitioned or clustered tables.

### How far BigQuery has been tested

The BigQuery tests run on a stand-in (`tests/fake_bigquery.py`) that executes
the statements on DuckDB and refuses what BigQuery refuses: transactions
around DDL, unqualified tables in views, `CREATE OR REPLACE ... CLONE`, and so
on. The connector has signed in to a real project, created a dataset and
created tables. It has not completed a full build there.

To run the same tests on the real thing:

```bash
ASQL_TEST_BQ=my-project python3 -m pytest tests/test_bigquery.py
```

This creates datasets named `asql_t_...` in the project and deletes them
afterwards. The project needs billing turned on: without it BigQuery refuses
`INSERT`, `UPDATE` and `DELETE`, which incremental builds and ASQL's own run
log both use. If you try it, please open an issue with what happened.

## Environments

One project, several databases:

```toml
# asql.toml
db = "dev.sqlite"
schema = "seed.sql"

[env.prod]
db = "postgresql://etl:${PGPASSWORD}@db.internal/warehouse"
prefix = "prod_"
```

`asql build --env prod` uses that section on top of the top-level settings.
The full list of settings is in [Commands](commands.md#asqltoml).

## Printing SQL for a database with no connector

```bash
asql compile core.backend.retail.Orders --to snowflake
```

```bash
asql build --dry-run --to snowflake > build.sql
```

sqlglot does the translation. ASQL cannot run or verify the result for you.
