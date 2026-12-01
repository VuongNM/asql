# Tutorial: a project in ten minutes

This goes through [`examples/quickstart`](../examples/quickstart), a project
of four files about a bike-share scheme. Two raw tables, `trips` and
`stations`, become three tables you could put on a dashboard. On the way you
will make a typo and load a bad row, to see what ASQL does about each.

It runs on SQLite, which comes with Python, so there is no database to set up.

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

The last command loads the raw data: seven `trips` and three `stations`. If
you have no `sqlite3` command, this does the same:

```bash
asql shell --init seed.sql < /dev/null
```

A project is a folder with an `asql.toml` in it. This one has two lines:

```toml
db = "bikes.sqlite"       # where the tables live
schema = "seed.sql"       # lets `asql check` know the raw tables without opening the database
```

## 2. Name a query with LET

Open `Rides.asql`. It turns raw trips into rides:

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
with `FROM rides`, as if it were a table. The last statement, a plain
`SELECT`, is what the file returns.

In plain SQL you would write `rides` as a CTE, and then only that one
statement could use it. A `LET` belongs to the file. `long_rides` reads it
here, and in step 3 another file reads `long_rides`.

`MIN_SECONDS` and `LONG_RIDE` are constants from `Settings.asql`:

```sql
CONST MIN_SECONDS INTEGER = 60;   -- shorter than this is a false start, not a ride
CONST LONG_RIDE   INTEGER = 60;   -- minutes
```

`IMPORT Settings.*` brings both into `Rides.asql` under their short names.
The two numbers now have one home. If "a long ride" becomes 45 minutes, you
change it there and nowhere else.

## 3. Read a LET from another file

`LongRides.asql` is four lines:

```sql
SELECT r.day, s.name AS station, r.minutes
FROM Rides.long_rides r
JOIN stations s ON s.id = r.station_id
ORDER BY r.minutes DESC;
```

`Rides` is the file and `long_rides` is the `LET` inside it. A file's path is
its name, so you did not have to register `Rides` anywhere, and when you read
`Rides.long_rides` you know which file to open.

Your database never sees a `LET`. Ask for the SQL it will get:

```
$ asql compile LongRides
WITH
  Rides__rides AS (
    SELECT id                 AS ride_id,
           bike_id,
           from_station       AS station_id,
           date(started_at)   AS day,
           seconds / 60       AS minutes,
           member = 1         AS is_member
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
value. You can paste this into any SQL client and it runs.

## 4. Run one

```
$ asql run LongRides
 day        | station     | minutes
------------+-------------+---------
 2026-11-04 | Opera House |      75
 2026-11-02 | Old Quarter |      65
(2 rows)
```

`run` compiles the file, sends the query and prints the rows. It writes
nothing to the database.

To try another threshold you don't have to edit `Settings.asql`:

```
$ asql run LongRides --set LONG_RIDE=40
 day        | station     | minutes
------------+-------------+---------
 2026-11-04 | Opera House |      75
 2026-11-02 | Old Quarter |      65
 2026-11-03 | West Lake   |      48
(3 rows)
```

## 5. Make a typo

In `BusiestStations.asql`, change `r.minutes` to `r.minuts`. Then:

```
$ asql check
error: BusiestStations.asql:3: there is no column named minuts in r. Did you mean minutes? (it has ride_id, bike_id, station_id, day, minutes, is_member)
1 problem in 4 models
```

`check` did not open the database. It read the `CREATE TABLE` statements in
`seed.sql`, worked out the columns of every `LET` and every file from them,
and found that `r` has no `minuts`.

In plain SQL you would learn this when the query runs, which for a nightly
job is at night. Put the `e` back before going on.

## 6. Build the tables

```
$ asql build
  built    Rides                  6 rows      6 ms  4 checks ok
  built    BusiestStations        3 rows      2 ms  1 check ok
  built    LongRides              2 rows      1 ms
3 built in bikes.sqlite (0.0 s)
```

Each file is now a table with the file's name:

```bash
sqlite3 bikes.sqlite "SELECT * FROM BusiestStations"
```

`Settings` has only constants, so it has no table. You did not say what order
to build in. `Rides` went first because the other two read it.

## 7. Load a bad row

The "4 checks ok" are the `EXPECT` lines at the bottom of `Rides.asql`:

```sql
EXPECT UNIQUE (ride_id);
EXPECT NOT NULL (ride_id, station_id, day);
EXPECT minutes > 0;
EXPECT station_id IN (SELECT id FROM stations);
```

Point one trip at a station that does not exist, and build again:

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

ASQL wrote the new `Rides` next to the old one and ran the four checks on the
new copy. One failed, so it dropped the copy. The `Rides` table that a
dashboard would be reading still has the six good rows from step 6:

```bash
sqlite3 bikes.sqlite "SELECT count(*) FROM Rides"
```

Fix the row and carry on from where the run stopped:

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

`--changed` built `Rides` because its last build failed, and
`BusiestStations` because it reads `Rides`. It left `LongRides` alone: that
table was built in step 6 and its file has not changed since.

## 8. Look around

Where does each column of a table come from?

```
$ asql lineage BusiestStations
name      TEXT     <- stations.name
district  TEXT     <- stations.district
rides     INTEGER  <- (not from a column)
minutes   INTEGER  <- trips.seconds
```

`asql shell` is a session where you can set a `LET` and look at it:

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

`asql docs` writes `asql-docs.html`, one page with every table, its columns,
where each column comes from, and a picture of what reads what.

## Where next

- [The language](language.md): `LET` with arguments, constants, imports, how a name is looked up.
- [Building tables](builds.md): views, incremental tables, `--changed`, what a failed build leaves behind.
- [Schedules](schedules.md): `PERSIST x DAILY AT 07:00` and `asql refresh`.
- [Databases](databases.md): DuckDB, Postgres and BigQuery.
- [`examples/shop`](../examples/shop) and [`examples/web_events`](../examples/web_events): two bigger projects.
