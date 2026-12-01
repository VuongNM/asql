# The language

A `.asql` file is SQL with a few extra statements. ASQL reads those
statements itself. Everything else is SQL in your database's dialect, and it
reaches the database as you wrote it.

| Statement | What it does |
|---|---|
| `LET name AS <query>;` | Names a query. Later statements read it with `FROM name`. |
| `LET name(a, b) AS <query>;` | A query with arguments. Call it with `FROM name(1, 'x')`. |
| `CONST name = <value>;` | A constant: a number, text, a list `('a', 'b')`, or any expression. |
| `CONST name TYPE = <value>;` | A typed constant. `asql check` rejects a value of the wrong type. |
| `IMPORT a.b.c;` | Gives another file or namespace a short name. `USE` is the same statement. |
| `BUILD AS TABLE \| VIEW \| INCREMENTAL BY col [KEY col, ...];` | How `asql build` stores the file. See [Building tables](builds.md). |
| `EXPECT ...;` | A data test. See [Building tables](builds.md#data-tests). |
| `PERSIST name ...` | Stores one `LET` as its own table, on a schedule. See [Schedules](schedules.md). |
| `<query>` | The final query: what the file returns. |

Every statement ends in `;`. `IMPORT`, `LET`, `CONST` and `BUILD` go above the
final query. `EXPECT` and `PERSIST` go below it. If you mix them up, ASQL says
where:

```
error: Late.asql:2: only EXPECT and PERSIST can follow the final query (it started on line 1). Put USE, LET, CONST and BUILD above it.
```

The examples on this page read two raw tables, `orders` and `customers`, from
[`examples/shop/seed.sql`](../examples/shop/seed.sql).

## LET

```sql
LET paid AS
SELECT * FROM orders WHERE status = 'paid';

LET by_customer AS
SELECT customer_id, sum(amount_cents) AS total FROM paid GROUP BY customer_id;

SELECT * FROM by_customer WHERE total > 100000;
```

A `LET` can read what was set above it and nothing below it. You read a file
from top to bottom, and each name you meet has already been explained.

A file does not need a final query. Without one it returns its last `LET`:

```sql
-- core/backend/retail/Customers.asql
LET customers AS
SELECT id AS customer_id, name, country
FROM customers;
```

### Setting a name twice

You can set a name again, and the second `LET` reads the first. This is for a
result you build in steps, where the steps are not worth a name each.

```sql
LET paid AS SELECT * FROM orders WHERE status = 'paid';
LET paid AS SELECT * FROM paid WHERE amount_cents >= 100000;   -- reads the line above

SELECT id, amount_cents FROM paid;
```

```
$ asql compile Twice
WITH
  paid AS (
    SELECT * FROM orders WHERE status = 'paid'
  ),
  paid__2 AS (
    SELECT * FROM paid WHERE amount_cents >= 100000
  )
SELECT id, amount_cents FROM paid__2 AS paid;
```

### A LET with the name of a real table

Raw tables often need cleaning, and the clean version deserves the good name.
So a `LET` may take the name of the table it reads:

```sql
LET orders AS
SELECT id AS order_id, amount_cents / 100.0 AS amount FROM orders;   -- the real table

SELECT * FROM orders WHERE amount >= 1000;                           -- the LET
```

On the first line no `LET` called `orders` exists yet, so the name means the
table. After it, the name means the `LET`:

```
$ asql compile Clean
WITH
  Clean__orders AS (
    SELECT id AS order_id, amount_cents / 100.0 AS amount FROM orders
  )
SELECT * FROM Clean__orders AS orders WHERE amount >= 1000;
```

This only works when the `LET` comes first. Here an earlier statement already
read `orders`:

```sql
LET recent AS
SELECT * FROM orders WHERE created_at >= '2026-11-01';

LET orders AS
SELECT id AS order_id, amount_cents / 100.0 AS amount FROM orders;

SELECT * FROM recent;
```

```
$ asql check
error: Bad.asql:2: 'orders' is used before it is set (LET orders is on line 4)
```

ASQL stops because `orders` would mean the raw table on line 2 and the clean
one further down, and someone reading the file could easily miss that. Move
the `LET` up, or quote the name on line 2 if you do want the raw table there.

### Quoted names

ASQL never looks up a quoted name. `"orders"` is the real table, whatever
`LET`s exist:

```sql
LET orders AS
SELECT id AS order_id, amount_cents / 100.0 AS amount FROM orders;

SELECT count(*) AS cleaned, (SELECT count(*) FROM "orders") AS raw
FROM orders;
```

In the compiled SQL the unquoted `orders` became `Quoted__orders` and the
quoted one was left alone.

### WITH inside a query

You can still write `WITH` in any query. If a CTE has the same name as a
`LET`, the CTE wins inside that query:

```sql
LET paid AS SELECT * FROM orders WHERE status = 'paid';

WITH paid AS (SELECT * FROM orders WHERE status = 'shipped')
SELECT count(*) AS n FROM paid;
```

```
$ asql run OwnWith
 n
---
 1
(1 row)
```

One order is shipped, so the query read its own `paid`. The reason for this
rule is that SQL you paste into a `.asql` file should keep the meaning it had
before.

### Names that SQL reserves

A file can be called `Order.asql` and a `LET` can be called `group`. ASQL adds
the quotes where the database needs them:

```sql
-- Order.asql
LET group AS
SELECT customer_id, count(*) AS orders FROM orders GROUP BY customer_id;

SELECT * FROM group;
```

```
$ asql compile Order
WITH
  "group" AS (
    SELECT customer_id, count(*) AS orders FROM orders GROUP BY customer_id
  )
SELECT * FROM "group" AS "group";
```

## LET with arguments

Sometimes you need the same query with different values. Copying it invites
the copies to drift apart, so a `LET` can take arguments:

```sql
LET orders_since(start_date, min_cents) AS
SELECT * FROM orders
WHERE created_at >= start_date AND amount_cents >= min_cents;

SELECT 'november' AS period, count(*) AS big_orders FROM orders_since('2026-11-01', 90000)
UNION ALL
SELECT 'all time', count(*) FROM orders_since('2026-01-01', 90000);
```

ASQL puts the arguments into the query text. Each different call becomes its
own step:

```
$ asql compile Since
WITH
  orders_since__a1864e AS (
    SELECT * FROM orders
    WHERE created_at >= '2026-11-01' AND amount_cents >= 90000
  ),
  orders_since__743126 AS (
    SELECT * FROM orders
    WHERE created_at >= '2026-01-01' AND amount_cents >= 90000
  )
SELECT 'november' AS period, count(*) AS big_orders FROM orders_since__a1864e AS orders_since
UNION ALL
SELECT 'all time', count(*) FROM orders_since__743126 AS orders_since;
```

Two calls with the same arguments share one step.

An argument is a value, an expression or a constant. It cannot be a table.
That way the tables a `LET` reads are the ones written in it, and you can see
them without hunting for every call.

```sql
LET top(t) AS SELECT * FROM t LIMIT 3;
SELECT * FROM top(orders);
```

```
error: Tbl.asql:1: t is an argument of top, and an argument can't stand for a table. Arguments are values.
```

A call gives a table, so it goes where a table goes: after `FROM` or `JOIN`.

A `LET` cannot call itself. ASQL would have to paste the query into itself
with new arguments each time, and that never ends.

```sql
-- Rec.asql
LET down(n) AS
SELECT n AS n UNION ALL SELECT * FROM Rec.down(n - 1);
```

```
error: Rec.asql:1: down calls itself, directly or through another LET. A LET can't be recursive.
```

For a recursive query, write `WITH RECURSIVE` inside the `LET`. That part is
plain SQL and your database runs it.

## CONST

A number or a list that appears in several queries should be written once.

```sql
CONST COUNTED = ('paid', 'shipped');
CONST CENTS REAL = 100.0;
CONST SINCE DATE = '2026-11-01';

SELECT id, amount_cents / CENTS AS amount
FROM orders
WHERE status IN COUNTED AND created_at >= SINCE;
```

```
$ asql compile Report
SELECT id, amount_cents / 100.0 AS amount
FROM orders
WHERE status IN ('paid', 'shipped') AND created_at >= '2026-11-01';
```

ASQL puts the value in wherever a column name could stand. It does not touch
aliases, `t.name`, or function names. A constant has to be set above the line
that uses it.

The type is optional. With one, `asql check` compares it with the value:

```sql
CONST CENTS REAL = 'a hundred';
```

```
error: Typed.asql:1: CONST CENTS is declared REAL, but its value 'a hundred' is TEXT
```

### Constants and columns with the same name

`LET` and `CONST` names ignore case, as SQL names do. `Since` and `SINCE` are
the same constant. It also means a constant `STATUS` and a column `status` are
the same word:

```sql
CONST STATUS = 'paid';
SELECT * FROM orders WHERE status = STATUS;
```

ASQL would replace both, the query would compare `'paid'` with `'paid'`, and
every row would come back. Nothing would fail. So `asql check` stops here:

```
error: Paid.asql:2: status is a column of orders and also the constant Paid.STATUS. Names ignore case, so the constant's value would be used for both. Rename the constant, or write the column as t.status.
```

### Changing a constant for one run

```
$ asql run Report --set SINCE=2026-11-10
 id | amount
----+--------
  7 |    600
  8 |   1500
(2 rows)
```

`SINCE` holds a date, so you can leave the quotes off. A name that is no
constant is an error, so a typo does not go by unnoticed:

```
$ asql run Report --set SINSE=2026-11-10
error: --set SINSE: there is no constant named SINSE. Did you mean SINCE?
```

## Files are names

The path of a file is the name of what it returns. ASQL keeps no list of
models, and there is no `ref()`. To find where `core.backend.retail.Orders`
comes from, you open the file with that name.

Dots and folders mean the same thing, and you can mix them:

```
core.backend.retail.Orders.asql          ->  core.backend.retail.Orders
core/backend/retail/Customers.asql       ->  core.backend.retail.Customers
analytics/reports.TopCustomers.asql      ->  analytics.reports.TopCustomers
```

Paths are case-sensitive, because they are file names. `Orders` and `orders`
are two different files.

From any file you can read another file, one `LET` inside it, or one of its
constants:

```sql
SELECT * FROM core.backend.retail.Orders;           -- what the file returns
SELECT * FROM core.backend.retail.Orders.counted;   -- a LET inside it
SELECT core.config.Settings.BIG_ORDER;              -- a CONST inside it
```

Files in the same namespace need no prefix. Inside `core.backend.retail`,
`FROM Orders` and `FROM Customers` work as they are. `asql ls` prints the
whole tree:

```
$ asql ls
BusiestStations   (per_station)
LongRides
Rides   (rides, long_rides)
Settings   (MIN_SECONDS, LONG_RIDE)
```

## IMPORT

Long paths get tiring to type. `IMPORT` gives a short name to a file, to
everything in a namespace, or to the namespace itself:

```sql
IMPORT core.backend.retail.Orders;             -- one file:       FROM Orders
IMPORT core.backend.retail.Orders AS o;        -- one file:       FROM o
IMPORT core.backend.retail.*;                  -- every file:     FROM Orders, FROM Customers
IMPORT core.backend.retail AS retail;          -- the namespace:  FROM retail.Orders
IMPORT core.config.Settings.*;                 -- a file's LETs and CONSTs by short name
```

An import that points at nothing is an error:

```
error: analytics/reports/Amb.asql:1: IMPORT core.backend.retial.Orders: nothing lives under core.backend.retial.Orders. Did you mean core.backend.retail.Orders?
```

If two imports give the same short name, ASQL does not choose between them.
Using the name is an error until you write the full path:

```sql
IMPORT core.backend.retail.Orders;
IMPORT analytics.daily.Morning.orders AS Orders;

SELECT * FROM Orders;
```

```
error: analytics/reports/Amb.asql:4: 'Orders' could be core.backend.retail.Orders or analytics.daily.Morning.orders. Write the full path.
```

## How a name is looked up

Where a table is expected, ASQL tries these in order and takes the first one
that exists:

1. a `LET` set earlier in the same file
2. an `IMPORT`
3. a neighbour in the same namespace
4. the full path from the project root
5. a real table in the database

The nearest thing wins, so a file keeps its meaning when someone adds a table
with the same name far away from it.

Real tables come last, and that can surprise you once. If a top-level folder
has the same name as a schema in your database (a folder `raw/` and a table
`raw.events`), `FROM raw.events` looks for a file `raw/events.asql`. Rename
the folder, or quote the table: `"raw"."events"`.

## Comments and text

`-- to the end of the line` and `/* between these */`. A comment at the top of
a file becomes its description in `asql docs`.

Text is read the way your database reads it: `'it''s'` everywhere,
`$$dollar quotes$$` and `E'it\'s'` on Postgres and DuckDB, and backslashes,
`"double quotes"` and `#` comments on BigQuery. A `;` inside any of them does
not end the statement.

## What ASQL leaves alone

ASQL finds statements, names and parentheses. In your `SELECT` it swaps names
for other names and constants for values, and changes nothing else. Window
functions, `UNION`, subqueries, JSON operators and whatever else your database
offers go through as written.

A `.asql` file holds queries. `INSERT`, `UPDATE` and your own `CREATE TABLE`
are not supported:

```
error: Ins.asql:1: expected a query (SELECT ...), found INSERT
```
