-- One more day arrives, and event 9 is corrected (it was a view of /docs).
INSERT INTO raw_events VALUES
  (11, 105, '2026-11-04 07:30:00', 'view',   '/'),
  (12, 105, '2026-11-04 07:31:00', 'view',   '/pricing'),
  (13, 101, '2026-11-04 12:00:00', 'view',   '/docs');
UPDATE raw_events SET page = '/docs' WHERE event_id = 9;
