-- Three days of page events. Load with:  duckdb events.duckdb < seed.sql
-- (or, without the duckdb command:  python3 load.py seed.sql)
DROP TABLE IF EXISTS raw_events;
CREATE TABLE raw_events (event_id INTEGER, user_id INTEGER, seen_at TIMESTAMP, kind VARCHAR, page VARCHAR);

INSERT INTO raw_events VALUES
  (1, 101, '2026-11-01 09:00:00', 'view',   '/'),
  (2, 101, '2026-11-01 09:01:10', 'view',   '/pricing'),
  (3, 101, '2026-11-01 09:03:30', 'signup', '/signup'),
  (4, 102, '2026-11-01 14:20:00', 'view',   '/'),
  (5, 103, '2026-11-02 08:05:00', 'view',   '/pricing'),
  (6, 103, '2026-11-02 08:06:00', 'signup', '/signup'),
  (7, 101, '2026-11-02 10:00:00', 'view',   '/docs'),
  (8, 104, '2026-11-03 11:11:00', 'view',   '/'),
  (9, 102, '2026-11-03 16:40:00', 'view',   '/pricing'),
  (10, 102, '2026-11-03 16:42:00', 'signup', '/signup');
