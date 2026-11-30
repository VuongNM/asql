# The language

A `.asql` file is a list of statements, each ending in `;`. ASQL knows seven
kinds of statement. Anything else is ordinary SQL in your database's dialect,
passed through untouched.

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

## LET

```sql
LET paid AS
SELECT * FROM orders WHERE status = 'paid';

LET by_customer AS
SELECT customer_id, sum(amount) AS total FROM paid GROUP BY customer_id;

SELECT * FROM by_customer WHERE total > 100;
```

A `LET` sees what was set above it and nothing below. If the file has no final
query, the last `LET` is what it returns.

**You can set a name twice.** The second one reads the first:

```sql
LET revenue AS SELECT * FROM RevenuePerCustomer;
LET revenue AS SELECT * FROM revenue WHERE revenue >= 500;   -- reads the line above
```

**A `LET` can share a name with a real table.** At the point where `orders` is
being defined, no variable called `orders` exists yet, so the name still means
the table:

```sql
LET orders AS
SELECT id AS order_id, amount_cents / 100.0 AS amount FROM orders;   -- the real table

SELECT * FROM orders;                                                -- the LET
```

That lets you clean a table under its own name and have the remaining
statements read the clean version.

It only works in the `LET` itself. If an earlier statement reads `orders` and a
later one sets `LET orders`, ASQL stops with "'orders' is used before it is
set", because one name meaning two things in one file is how wrong numbers get
shipped. Quote the name when you do mean the real table.

**A quoted name is never looked up.** `FROM "orders"` always means the real table.

**Your own `WITH` still works.** Inside a query, a CTE you define wins over a
`LET` of the same name, in the part of the query where the CTE is visible.

**Any name is fine**, including ones SQL reserves. A file called `Order.asql`
or `LET group AS ...` works; ASQL quotes the name where it has to.

## LET with arguments

```sql
LET orders_since(start_date, min_amount) AS
SELECT * FROM Orders
WHERE order_date >= start_date AND amount >= min_amount;

SELECT * FROM orders_since('2026-11-01', 500);
```

ASQL pastes the arguments into the query. They can be values, expressions or
constants. They cannot be tables. Each distinct call becomes its own step in
the compiled SQL, so calling `orders_since` twice with different arguments
costs two steps.

A call gives a table, so it goes where a table can go: after `FROM` or `JOIN`.
A `LET` cannot call itself, directly or through another one.

## CONST

```sql
CONST COUNTED_STATUSES = ('paid', 'shipped');
CONST CENTS REAL = 100.0;
CONST SINCE DATE = '2026-11-01';

SELECT * FROM orders
WHERE status IN COUNTED_STATUSES AND created_at >= SINCE;
```

ASQL replaces a constant wherever a column name could go. It leaves aliases,
`t.name` and function names alone.

`LET` and `CONST` names ignore case, so `Since` and `SINCE` are the same
constant. That also means a constant `STATUS` and a column `status` are the
same word. If a query reads a table that has such a column, `asql check`
stops and tells you to rename the constant or write `t.status`. Without that
rule the query would compare `'paid' = 'paid'` and return every row.

A constant has to be set above the line that uses it.

Override a constant for one run with `--set`:

```bash
asql run Report --set SINCE=2026-12-01
```

If the constant holds text or a date you can leave the quotes off, as above.
`--set` with a name that is no constant is an error, so a typo cannot pass
unnoticed.

## Files are names

The path of a file is the name of what it returns. Dots and folders mean the
same thing, and you can mix them:

```
core.backend.retail.Orders.asql          ->  core.backend.retail.Orders
core/backend/retail/Customers.asql       ->  core.backend.retail.Customers
analytics/reports.TopCustomers.asql      ->  analytics.reports.TopCustomers
```

Model paths are case-sensitive, because they are file names.

From any file you can read another file, one `LET` inside it, or one of its constants:

```sql
SELECT * FROM core.backend.retail.Orders;           -- what the file returns
SELECT * FROM core.backend.retail.Orders.counted;   -- a LET inside it
SELECT core.config.Settings.RATE;                   -- a CONST inside it
```

Files in the same namespace need no prefix. Inside `core.backend.retail`,
`FROM Orders` and `FROM Customers` work as they are.

## IMPORT

Three forms, for three sizes of thing:

```sql
IMPORT core.backend.retail.Orders;             -- one file:       FROM Orders
IMPORT core.backend.retail.Orders AS o;        -- one file:       FROM o
IMPORT core.backend.retail.*;                  -- every file:     FROM Orders, FROM Customers
IMPORT core.backend.retail AS retail;          -- the namespace:  FROM retail.Orders
IMPORT core.config.Settings.*;                 -- a file's LETs and CONSTs by short name
```

`asql check` rejects an import that points at nothing. If two imports give the
same short name, using that name is an error until you write the full path.

## How a name is looked up

Where a table is expected, ASQL tries these in order and takes the first that exists:

1. a `LET` set earlier in the same file
2. an `IMPORT`
3. a neighbour in the same namespace
4. the full path from the project root
5. a real table in the database

One consequence: if a top-level folder has the same name as a schema in your
database (`raw/` and `raw.events`), the folder wins. Rename the folder, or
quote the table: `"raw"."events"`.

## Comments

`-- to the end of the line` and `/* between these */`. A comment at the top of
a file becomes its description in `asql docs`.

Text is read the way your database reads it: `'it''s'` everywhere,
`$$dollar quotes$$` and `E'it\'s'` on Postgres and DuckDB, and backslashes,
`"double quotes"` and `#` comments on BigQuery. A `;` inside any of them does
not end the statement.

## What ASQL does not touch

ASQL finds statements, names and parentheses. It never rewrites your `SELECT`
beyond swapping names for other names and constants for values. Window
functions, `UNION`, subqueries, JSON operators and whatever else your database
offers pass straight through.

Statements that are not queries (`INSERT`, `UPDATE`, your own `CREATE TABLE`)
are not supported in a `.asql` file.
