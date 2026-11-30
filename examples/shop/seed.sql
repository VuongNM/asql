-- Raw data the models read from. Load with:  sqlite3 shop.sqlite < seed.sql
DROP TABLE IF EXISTS customers;
DROP TABLE IF EXISTS orders;

CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, country TEXT);
CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, status TEXT,
                     amount_cents INTEGER, created_at TEXT);

INSERT INTO customers VALUES
  (1, 'An',    'VN'),
  (2, 'Binh',  'VN'),
  (3, 'Chloe', 'FR'),
  (4, 'Dmitri','FR'),
  (5, 'Emi',   'JP');

INSERT INTO orders VALUES
  (1, 1, 'paid',     120000, '2026-10-02 09:14:00'),
  (2, 1, 'paid',      45000, '2026-10-19 17:40:00'),
  (3, 2, 'paid',     300000, '2026-10-21 11:05:00'),
  (4, 2, 'refunded',  80000, '2026-11-01 08:30:00'),
  (5, 3, 'paid',      99000, '2026-11-03 20:12:00'),
  (6, 4, 'cancelled', 15000, '2026-11-04 13:00:00'),
  (7, 4, 'paid',      60000, '2026-11-10 10:10:00'),
  (8, 3, 'shipped',  150000, '2026-11-12 15:45:00');
