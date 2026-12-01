# Commands and settings

Run `asql` from anywhere inside a project. It looks for the nearest folder
with an `asql.toml` and takes that as the root. `asql COMMAND --help` lists
every option.

## Commands

| Command | What it does |
|---|---|
| `asql ls` | The tree of files, with the `LET`s and constants in each |
| `asql check [--json]` | Checks the whole project. Runs no query. |
| `asql compile MODEL [--to DIALECT]` | Prints the plain SQL for one file, translated if you ask |
| `asql run MODEL [--limit N]` | Runs one file and prints its rows. Writes nothing. |
| `asql build [MODEL...]` | Writes every file as a table. See [Building tables](builds.md). |
| `asql test [MODEL...]` | Runs the `EXPECT` tests without building |
| `asql log [-n RUNS]` | What the last build did |
| `asql refresh [--dry-run] [--now "DATE TIME"]` | Writes the `PERSIST` tables that are due. See [Schedules](schedules.md). |
| `asql refresh --watch [SECONDS]` | Keeps running and refreshes every minute (or every SECONDS) |
| `asql schedule [--now "DATE TIME"]` | The scheduled tables and how fresh they are |
| `asql lineage MODEL [COLUMN]` | Which real columns each output column comes from |
| `asql shell [MODEL]` | An interactive session |
| `asql fmt [PATH...] [--check]` | Formats files in place |
| `asql docs [--out FILE]` | One HTML page describing every file |
| `asql graph` | The dependency graph as Mermaid text |
| `asql def FILE LINE COL` | Where a name is defined (editors use this) |

`MODEL` is a dotted name (`core.backend.retail.Orders`) or a file path.

Every command takes these:

| Option | Meaning |
|---|---|
| `--root DIR` | The project folder, if you are not inside it |
| `--env NAME` | Use the `[env.NAME]` section of `asql.toml` |
| `--set NAME=VALUE` | Override a constant for this run. Repeat it for several. |

Commands that touch a database also take `--db FILE_OR_URL` and
`--engine sqlite|duckdb|postgres|bigquery`.

## Exit codes

`0` when everything worked.

`1` when a check found a problem, a build or test failed, a scheduled table
was stale under `ON STALE FAIL`, or `fmt --check` found a file it would
change. The message goes to standard error, with the file and line.

`2` when ASQL itself broke. It says "asql hit a bug". Run the command again
with `ASQL_DEBUG=1` to get the traceback, and please put it in a bug report.

## asql check

```
$ asql check
error: BusiestStations.asql:3: there is no column named minuts in r. Did you mean minutes? (it has ride_id, bike_id, station_id, day, minutes, is_member)
error: LongRides.asql:4: there is no table named statoins. Did you mean stations?
error: Pairs.asql:1: name is in both a and b. Write a.name.
3 problems in 5 models
```

`check` reads every file with an ordinary SQL parser
([sqlglot](https://github.com/tobymao/sqlglot)) and works out the columns and
types of every query. It can do that because a `.asql` file is SQL and not a
template. It reports:

- SQL that does not parse
- file, `LET` and table names that do not exist, with the closest match
- columns that do not exist, or that two tables in the query both have
- typed constants that hold the wrong kind of value
- a constant that is also a column of a table the query reads
- `EXPECT COLUMNS` lines the query does not meet
- circular references, and names used before they are set
- schedules that cannot work, such as a table due before its input

One run reports the problems in every file. Inside one file it reports names
and syntax first, and columns and types once those are right, because a
misspelt table makes every column under it look wrong.

To check columns, ASQL has to know the real tables. If `asql.toml` names a
schema file (`schema = "seed.sql"`, any file of `CREATE TABLE` statements), it
reads them from there and never connects. Otherwise it asks the database.
With neither it still checks names, syntax and everything else that does not
depend on a real table.

`asql check --json` prints the same problems as a list of
`{"file", "line", "message"}` objects, for editors and scripts.

## asql lineage

```
$ asql lineage BusiestStations
name      TEXT     <- stations.name
district  TEXT     <- stations.district
rides     INTEGER  <- (not from a column)
minutes   INTEGER  <- trips.seconds
```

Name a column to see the way it took:

```
$ asql lineage BusiestStations minutes
minutes  INTEGER  <- trips.seconds
                  passes through: Rides.rides -> Rides -> BusiestStations.per_station
```

## asql shell

A session is for trying a query before it goes into a file. Everything in the
project is in reach, and what you set is checked before it is sent to the
database.

```
$ asql shell
asql> LET hk AS SELECT * FROM BusiestStations WHERE district = 'Hoan Kiem';
hk is set. Columns: name TEXT, district TEXT, rides INTEGER, minutes INTEGER
asql> hk;
 name        | district  | rides | minutes
-------------+-----------+-------+---------
 Old Quarter | Hoan Kiem |     2 |      74
 Opera House | Hoan Kiem |     1 |      75
(2 rows)
asql> \d hk
LET hk AS SELECT * FROM BusiestStations WHERE district = 'Hoan Kiem';
columns: name TEXT, district TEXT, rides INTEGER, minutes INTEGER
reads:   BusiestStations
```

| In the session | What it does |
|---|---|
| any query, ending in `;` | Runs it. It can read files, their `LET`s, and what you set in the session. |
| `LET` / `CONST` | Sets a name for the session |
| `name;` | Shows the rows of a `LET`, a file, or a `LET` inside a file (`Rides.long_rides;`) |
| `\vars` | Every `LET` and constant you have set, with its columns or value |
| `\d NAME` | Definition, columns and inputs |
| `\sql NAME` | The plain SQL it compiles to |
| `\lineage NAME [COLUMN]` | Which real columns it comes from |
| `\ls`, `\cd PATH`, `\tree` | Walk the tree. Inside a namespace its files need no prefix. |
| `\load MODEL` | Brings a file's `LET`s and `CONST`s into the session, to look at them one by one |
| `\tables` | Real tables in the database |
| `\reload`, `\reset`, `\q` | Re-read the files, clear what you set, quit |

`asql shell MODEL` starts with that file loaded.

## asql fmt

```sql
let members as select ride_id,day,minutes from Rides where is_member;
select day, count(*) rides, sum(minutes) total from members group by day order by day;
```

```
$ asql fmt Messy.asql
formatted Messy.asql
```

```sql
LET members AS
SELECT
  ride_id,
  day,
  minutes
FROM Rides
WHERE
  is_member;

SELECT
  day,
  COUNT(*) AS rides,
  SUM(minutes) AS total
FROM members
GROUP BY
  day
ORDER BY
  day;
```

`fmt` changes the layout and the case of keywords, and it writes the optional
`AS` before an alias. It must not change what a query means, so after
sqlglot's printer has run, `fmt` compares the result with your text word by
word. If the printer changed anything else, `fmt` keeps that statement as you
wrote it. This happens when:

- there is a comment inside the statement, since moving it could comment out code
- the printer would spell something differently (`ifnull` as `COALESCE`, `!=` as `<>`)
- a column has no alias, since its name is the text as you wrote it (`count(*)`)

`asql fmt --check` changes nothing and exits with 1 if a file would change.
Use it in a pre-commit hook or in CI.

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

Paths are relative to the folder that holds `asql.toml`.

`${NAME}` in a value is read from the environment. If the variable is not set,
the command stops:

```
error: asql.toml uses ${PGPASSWORD}, but PGPASSWORD is not set in the environment
```

ASQL reads this file strictly. A setting it does not know, a section that is
not `[env.NAME]`, or a line it cannot read stops the command:

```
error: asql.toml:2: asql has no setting named shema (did you mean schema?). The settings are: db, engine, schema, dialect, sep, prefix, layout, timezone, on_stale.
```

If ASQL skipped a line it did not understand, a typo in `db` under
`[env.prod]` would send the next build to the wrong database without a word.

`--db` on the command line and a URL in `db` both say which kind of database
they mean, and that wins over `engine`.

## Editor support

[`editors/vscode`](../editors/vscode) is a small VS Code extension: syntax
colours, go to definition, hover, and problems underlined on save. It calls
`asql check --json` and `asql def`. It has no build step. It has not had much
use yet, so expect rough edges.
