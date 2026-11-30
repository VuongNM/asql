# Commands and settings

Run `asql` from anywhere inside a project. It finds the nearest folder with an
`asql.toml` and treats that as the root. `asql COMMAND --help` lists every option.

## Commands

| Command | What it does |
|---|---|
| `asql ls` | The tree of files and the variables in each |
| `asql check [--json]` | Static check. Runs nothing. |
| `asql compile MODEL [--to DIALECT]` | Print the plain SQL for one file, optionally translated |
| `asql run MODEL [--limit N]` | Run one file and print its rows. Writes nothing. |
| `asql build [MODEL...]` | Write every file as a table. See [Building tables](builds.md). |
| `asql test [MODEL...]` | Run `EXPECT` checks without building |
| `asql log [-n RUNS]` | What the last build did |
| `asql refresh [--dry-run] [--now "DATE TIME"]` | Write the `PERSIST` tables that are due. See [Schedules](schedules.md). |
| `asql refresh --watch [SECONDS]` | Keep running and refresh every minute (or every SECONDS) |
| `asql schedule [--now "DATE TIME"]` | The scheduled tables and how fresh they are |
| `asql lineage MODEL [COLUMN]` | Which real columns each output column comes from |
| `asql shell [MODEL]` | Interactive session |
| `asql fmt [PATH...] [--check]` | Format files in place |
| `asql docs [--out FILE]` | One HTML page describing every file |
| `asql graph` | The dependency graph as Mermaid text |
| `asql def FILE LINE COL` | Where a name is defined (editors use this) |

`MODEL` is a dotted name (`core.backend.retail.Orders`) or a file path.

Options every command takes:

| Option | Meaning |
|---|---|
| `--root DIR` | The project folder, if you are not inside it |
| `--env NAME` | Use the `[env.NAME]` section of `asql.toml` |
| `--set NAME=VALUE` | Override a constant for this run. Repeat it for several. |

Commands that touch a database also take `--db FILE_OR_URL` and
`--engine sqlite|duckdb|postgres|bigquery`.

## Exit codes

`0` when everything worked. `1` when a check found a problem, a build or test
failed, a scheduled table was stale under `ON STALE FAIL`, or `fmt --check`
found a file it would change. Errors go to standard error with the file and line.

If ASQL itself breaks it says "asql hit a bug" and exits with `2`. Run the
command again with `ASQL_DEBUG=1` to get the traceback for a bug report.

## asql check

```
$ asql check
error: BusiestStations.asql:3: there is no column named minuts in r. Did you mean minutes? (it has ride_id, bike_id, station_id, day, minutes, is_member)
error: LongRides.asql:4: there is no table named statoins. Did you mean stations?
error: Pairs.asql:1: name is in both a and b. Write a.name.
3 problems in 5 models
```

`check` parses every file with [sqlglot](https://github.com/tobymao/sqlglot) and reports:

- SQL that does not parse
- file, variable and table names that do not exist, with the closest match
- columns that do not exist, or that two tables both have
- typed constants holding the wrong kind of value
- a constant that is also a column of a table the query reads
- `EXPECT COLUMNS` contracts the query does not meet
- circular references, and names used before they are set
- schedules that cannot work (a table due before its input)

One run reports the problems in every file. Within one file it reports names
and syntax first, then columns and types once those are right.

To check columns it needs to know the real tables. It reads them from the
schema file if `asql.toml` names one (`schema = "seed.sql"`, any file of
`CREATE TABLE` statements), and from the database otherwise. With neither it
still checks names, syntax and everything that does not depend on a real table.

## asql shell

```
$ asql shell
asql> \cd core.backend.retail
asql core.backend.retail> LET vn AS SELECT * FROM Customers WHERE country = 'VN';
vn is set. Columns: customer_id INTEGER, name TEXT, country TEXT
asql core.backend.retail> vn;
 customer_id | name | country
-------------+------+---------
           1 | An   | VN
           2 | Binh | VN
(2 rows)
```

| In the session | What it does |
|---|---|
| any query, ending in `;` | Runs it. It can read files, their `LET`s, and what you set in the session. |
| `LET` / `CONST` | Sets a variable for the session. Checked before it reaches the database. |
| `name;` | Shows the rows of a variable, a file, or a `LET` inside a file |
| `\vars` | Every variable and constant you have set, with columns or value |
| `\d NAME` | Definition, columns and inputs |
| `\sql NAME` | The plain SQL it compiles to |
| `\lineage NAME [COLUMN]` | Which real columns it comes from |
| `\ls`, `\cd PATH`, `\tree` | Walk the tree. Inside a namespace its files need no prefix. |
| `\load MODEL` | Bring a file's `LET`s and `CONST`s into the session, to poke at them one by one |
| `\tables` | Real tables in the database |
| `\reload`, `\reset`, `\q` | Re-read the files, clear your variables, quit |

`asql shell MODEL` starts with that file loaded.

## asql fmt

`fmt` changes three things: the layout, the case of keywords, and it writes
the optional `AS` before an alias. It uses sqlglot's printer and then checks
the result word by word against what you wrote. If the printer wanted to
change anything else, `fmt` leaves that statement exactly as it was. That
happens when:

- there is a comment inside the statement (moving it could comment out code)
- the printer would spell something differently (`ifnull` as `COALESCE`, `!=` as `<>`)
- a column has no alias, since its name is the text as written (`count(*)`)

`asql fmt --check` changes nothing and exits with 1 if a file would change,
which suits a pre-commit hook or CI.

## asql.toml

```toml
db = "postgresql://etl:${PGPASSWORD}@db.internal:5432/warehouse"
schema = "tables.sql"
timezone = "Asia/Ho_Chi_Minh"

[env.dev]
db = "dev.sqlite"
```

| Key | Meaning | Default |
|---|---|---|
| `db` | Database file, `postgresql://` URL or `bigquery://project/dataset` | none: `check`, `compile` and `fmt` still work |
| `engine` | `sqlite`, `duckdb`, `postgres` or `bigquery` | worked out from `db` |
| `dialect` | The SQL dialect your files are written in | the engine's own |
| `schema` | A file of `CREATE TABLE` statements describing the real tables | read them from the database |
| `sep` | What joins the parts of a table name | `.` (`__` on BigQuery) |
| `prefix` | Put in front of every table name (`prod_`) | none |
| `layout` | `flat` (one name) or `schema` (namespace becomes a schema or dataset) | `schema` on Postgres, `flat` elsewhere |
| `timezone` | Time zone for schedules | the machine's |
| `on_stale` | `fail`, `warn` or `ignore`: the default for `PERSIST` lines | `fail` |

`${NAME}` anywhere in a value is read from the environment, and it is an error
if the variable is not set. Paths are relative to the folder that holds
`asql.toml`.

ASQL reads this file strictly. A setting it does not know, a section that is
not `[env.NAME]`, or a line it cannot read stops the command, because a typo
skipped in silence would send the next build to the wrong database.

`--db` on the command line and a URL in `db` say which database they mean, and
that wins over `engine`.

## Editor support

[`editors/vscode`](../editors/vscode) is a small VS Code extension: syntax
colours, go to definition, hover, and problems underlined on save. It shells
out to `asql check --json` and `asql def`. It has no build step, and it has not
had much use yet, so expect rough edges.
