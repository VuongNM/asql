# Tutorial: a project in ten minutes

You will build three tables about a bike-share scheme from two raw tables,
break one on purpose, and watch ASQL refuse to ship it. Everything runs on
SQLite, which Python already includes.

The finished project is in [`examples/quickstart`](../examples/quickstart).

## 1. Set up

```bash
pip install git+https://github.com/VuongNM/asql
```

```bash
git clone https://github.com/VuongNM/asql && cd asql/examples/quickstart
```

```bash
sqlite3 bikes.sqlite < seed.sql
```

That last command loads the raw data: seven `trips` and three `stations`. If
you have no `sqlite3` command, `asql shell --init seed.sql < /dev/null` does
the same.

A project is a folder with an `asql.toml` in it:

```toml
db = "bikes.sqlite"       # where the tables live
schema = "seed.sql"       # lets `asql check` know the raw tables without opening the database
```

## 2. Name a query with LET

Open `Rides.asql`. It turns raw trips into rides someone would recognise:

```sql
IMPORT Settings.*;

LET rides AS
SELECT id                 AS ride_id,
       bike_id,
       from_station       AS station_id,
       date(started_at)   AS day,
       seconds / 60       AS minutes,
       member = 1         AS is_member
FROM trips
WHERE seconds >= MIN_SECONDS;

LET long_rides AS
SELECT * FROM rides WHERE minutes >= LONG_RIDE;

SELECT * FROM rides;
```

`LET rides AS ...` gives the query a name. The statements below it read it
with `FROM rides`, the way you would read a table. The last statement, a plain
`SELECT`, is what the file returns.

`MIN_SECONDS` and `LONG_RIDE` come from `Settings.asql`:

```sql
CONST MIN_SECONDS INTEGER = 60;   -- shorter than this is a false start, not a ride
CONST LONG_RIDE   INTEGER = 60;   -- minutes
```

`IMPORT Settings.*` brings both into `Rides.asql` under their short names.

## 3. See the SQL it becomes

```
$ asql compile LongRides
WITH
  Rides__rides AS (
    SELECT id                 AS ride_id,
           ...
    FROM trips
    WHERE seconds >= 60
  ),
  Rides__long_rides AS (
    SELECT * FROM Rides__rides AS rides WHERE minutes >= 60
  )
SELECT r.day, s.name AS station, r.minutes
FROM Rides__long_rides r
JOIN stations s ON s.id = r.station_id
ORDER BY r.minutes DESC;
```

Each `LET` became a step of one `WITH` query, and each constant became its
value. You can paste the result into any SQL client.

`LongRides.asql` is four lines. It reads a `LET` that lives inside another file:

```sql
SELECT r.day, s.name AS station, r.minutes
FROM Rides.long_rides r
JOIN stations s ON s.id = r.station_id
ORDER BY r.minutes DESC;
```

`Rides` is the file, `long_rides` is the `LET` in it. A file's path is its name,
so there is nothing to register and no `ref()` to call.

## 4. Run one

```
$ asql run LongRides
 day        | station     | minutes
------------+-------------+---------
 2026-11-04 | Opera House |      75
 2026-11-02 | Old Quarter |      65
(2 rows)
```

Nothing was written to the database. `run` compiles the file and prints the rows.

Try a different threshold without touching a file:

```
$ asql run LongRides --set LONG_RIDE=40
 day        | station     | minutes
------------+-------------+---------
 2026-11-04 | Opera House |      75
 2026-11-02 | Old Quarter |      65
 2026-11-03 | West Lake   |      48
(3 rows)
```

## 5. Check before you run

Make a typo. In `BusiestStations.asql`, change `r.minutes` to `r.minuts`, then:

```
$ asql check
error: BusiestStations.asql:3: there is no column named minuts in r. Did you mean minutes? (it has ride_id, bike_id, station_id, day, minutes, is_member)
1 problem in 4 models
```

`check` never opened the database. It read the `CREATE TABLE` statements in
`seed.sql`, worked out the columns of every `LET` and every file from there,
and found that `r` has no `minuts`. Put the `e` back before going on.

## 6. Build the tables

```
$ asql build
  built    Rides                  6 rows      6 ms  4 checks ok
  built    BusiestStations        3 rows      2 ms  1 check ok
  built    LongRides              2 rows      1 ms
3 built in bikes.sqlite (0.0 s)
```

Each file is now a table with the file's name. `Settings` has only constants,
so it built nothing. ASQL worked out the order by itself: `Rides` first,
because the other two read it.

```bash
sqlite3 bikes.sqlite "SELECT * FROM BusiestStations"
```

## 7. Break the data

The "4 checks ok" are the `EXPECT` lines at the bottom of `Rides.asql`:

```sql
EXPECT UNIQUE (ride_id);
EXPECT NOT NULL (ride_id, station_id, day);
EXPECT minutes > 0;
EXPECT station_id IN (SELECT id FROM stations);
```

Point one trip at a station that does not exist and build again:

```bash
sqlite3 bikes.sqlite "UPDATE trips SET from_station = 9 WHERE id = 7"
```

```
$ asql build
  FAILED   Rides            EXPECT station_id IN (SELECT id FROM stations): 1 row breaks it
  skipped  BusiestStations  needs Rides
  skipped  LongRides        not run
0 built, 1 failed, 2 skipped in bikes.sqlite (0.0 s)
Old tables were left as they were. Fix the problem, then run: asql build --changed
```

ASQL built the new `Rides` beside the old one, ran the four checks on the new
copy, and threw the copy away when one failed. The `Rides` table your
dashboards read still has yesterday's good rows:

```bash
sqlite3 bikes.sqlite "SELECT count(*) FROM Rides"
```

Fix the data and carry on from where the run stopped:

```bash
sqlite3 bikes.sqlite "UPDATE trips SET from_station = 3 WHERE id = 7"
```

```
$ asql build --changed
  built    Rides                  6 rows      8 ms  4 checks ok
  built    BusiestStations        3 rows      2 ms  1 check ok
  current  LongRides
2 built, 1 up to date in bikes.sqlite (0.0 s)
```

`--changed` rebuilt `Rides` because its last build failed, and
`BusiestStations` because it reads `Rides`. `LongRides` was already right.

## 8. Look around

```
$ asql lineage BusiestStations
name      TEXT     <- stations.name
district  TEXT     <- stations.district
rides     INTEGER  <- (not from a column)
minutes   INTEGER  <- trips.seconds
```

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
asql> \q
```

`asql docs` writes one HTML page with every table, its columns, where each
column comes from, and a picture of what reads what.

## Where next

- [The language](language.md): `LET` with arguments, constants, imports, the lookup rules.
- [Building tables](builds.md): incremental tables, views, `--changed`, what happens on failure.
- [Schedules](schedules.md): `PERSIST x DAILY AT 07:00` and `asql refresh`.
- [Databases](databases.md): DuckDB, Postgres and BigQuery.
- [`examples/shop`](../examples/shop) and [`examples/web_events`](../examples/web_events): bigger projects.
