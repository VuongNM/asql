-- The raw data. Load it with:  sqlite3 bikes.sqlite < seed.sql
DROP TABLE IF EXISTS trips;
DROP TABLE IF EXISTS stations;

CREATE TABLE stations (id INTEGER PRIMARY KEY, name TEXT, district TEXT);
CREATE TABLE trips (id INTEGER PRIMARY KEY, bike_id INTEGER, from_station INTEGER,
                    started_at TEXT, seconds INTEGER, member INTEGER);

INSERT INTO stations VALUES
  (1, 'Old Quarter', 'Hoan Kiem'),
  (2, 'West Lake',   'Tay Ho'),
  (3, 'Opera House', 'Hoan Kiem');

INSERT INTO trips VALUES
  (1, 11, 1, '2026-11-02 07:58:00',  540, 1),
  (2, 12, 1, '2026-11-02 08:10:00', 3900, 0),
  (3, 11, 2, '2026-11-02 18:31:00', 1260, 1),
  (4, 13, 3, '2026-11-03 09:02:00',   20, 1),   -- 20 seconds: someone changed their mind
  (5, 12, 2, '2026-11-03 12:45:00', 2880, 0),
  (6, 13, 2, '2026-11-03 17:20:00',  780, 1),
  (7, 11, 3, '2026-11-04 08:15:00', 4500, 0);
