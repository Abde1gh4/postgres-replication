-- =====================================================================
-- Test queries for the "shop" dataset (run 01_test_dataset.sql first)
-- Through Pgpool:  psql -h 192.168.10.13 -p 9999 -U app_user -d appdb
-- Run blocks one by one; comments say what to look for.
-- =====================================================================
SET search_path = shop;
\timing on

-- =========================================================== 1. ROUTING
-- 1a. Read: should be served by the STANDBY (192.168.10.12)
-- Only STABLE functions: a VOLATILE one (e.g. pg_is_in_recovery()) forces Pgpool to the primary
SELECT inet_server_addr() AS served_by, current_setting('transaction_read_only') AS on_standby;

-- 1b. Inside an explicit write transaction: everything goes to the PRIMARY
BEGIN;
UPDATE inventory SET quantity = quantity WHERE product_id = 1;
SELECT inet_server_addr() AS served_by;      -- expect 192.168.10.11
ROLLBACK;

-- 1c. Force a read to the primary (Pgpool hint comment)
/*NO LOAD BALANCE*/ SELECT inet_server_addr() AS served_by;

-- ====================================================== 2. REPLICATION
-- 2a. Write a marker, then read it back (read-after-write consistency)
CREATE TABLE IF NOT EXISTS repl_probe (id serial PRIMARY KEY, ts timestamptz DEFAULT clock_timestamp());
INSERT INTO repl_probe DEFAULT VALUES RETURNING id, ts;
SELECT max(id), max(ts), inet_server_addr() FROM repl_probe;   -- served by standby: same id = replicated

-- 2b. Bulk write, then watch the lag (run the lag query on DB2 directly)
INSERT INTO orders (customer_id, status, created_at)
SELECT 1 + (random() * 999)::int, 'pending', now() FROM generate_series(1, 50000);
-- On DB2:  SELECT now() - pg_last_xact_replay_timestamp() AS replication_delay;
-- On DB1:  SELECT client_addr, replay_lag FROM pg_stat_replication;
DELETE FROM orders o WHERE o.status = 'pending' AND o.created_at > now() - interval '10 minutes'
  AND NOT EXISTS (SELECT 1 FROM order_items oi WHERE oi.order_id = o.order_id);

-- 2c. Must FAIL when connected directly to DB2 (read-only):
-- psql -h 192.168.10.12 -U app_user -d appdb -c "INSERT INTO shop.repl_probe DEFAULT VALUES;"

-- ======================================================= 3. ANALYTICS
-- 3a. Revenue per month, last 12 months
SELECT date_trunc('month', created_at)::date AS month,
       count(*) AS orders, sum(total) AS revenue, round(avg(total), 2) AS avg_basket
FROM orders
WHERE status <> 'cancelled' AND created_at >= now() - interval '12 months'
GROUP BY 1 ORDER BY 1;

-- 3b. Top 10 customers by spend (join + aggregate)
SELECT c.customer_id, c.full_name, r.name AS region,
       count(o.order_id) AS orders, sum(o.total) AS spent
FROM customers c
JOIN orders o  ON o.customer_id = c.customer_id AND o.status <> 'cancelled'
JOIN regions r ON r.region_id = c.region_id
GROUP BY c.customer_id, c.full_name, r.name
ORDER BY spent DESC LIMIT 10;

-- 3c. Best-selling products per category (window function)
SELECT * FROM (
  SELECT cat.name AS category, p.name AS product, sum(oi.quantity) AS units,
         rank() OVER (PARTITION BY cat.name ORDER BY sum(oi.quantity) DESC) AS rnk
  FROM order_items oi
  JOIN products p    ON p.product_id = oi.product_id
  JOIN categories cat ON cat.category_id = p.category_id
  GROUP BY cat.name, p.name
) t WHERE rnk <= 3 ORDER BY category, rnk;

-- 3d. Running total of daily revenue (window over a view)
SELECT day, revenue, sum(revenue) OVER (ORDER BY day) AS cumulative
FROM v_daily_sales WHERE day >= current_date - 30 ORDER BY day;

-- 3e. Customers who never ordered (anti-join)
SELECT count(*) FROM customers c
WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id);

-- 3f. JSONB: featured red products (uses the GIN index)
SELECT product_id, name, price FROM products
WHERE attributes @> '{"color":"red","featured":true}' ORDER BY price DESC LIMIT 10;

-- ================================================== 4. INDEXING / PLANS
-- 4a. Seq scan on orders.status (no index) — note the time
EXPLAIN (ANALYZE, BUFFERS) SELECT count(*) FROM orders WHERE status = 'pending';

-- 4b. Create the index on the primary, it replicates to the standby
CREATE INDEX IF NOT EXISTS orders_status_idx ON orders (status);
EXPLAIN (ANALYZE, BUFFERS) SELECT count(*) FROM orders WHERE status = 'pending';

-- 4c. Unindexed foreign key: slow join from product side
EXPLAIN ANALYZE SELECT count(*) FROM order_items WHERE product_id = 42;
CREATE INDEX IF NOT EXISTS order_items_product_idx ON order_items (product_id);
EXPLAIN ANALYZE SELECT count(*) FROM order_items WHERE product_id = 42;

-- 4d. Deliberately slow query (>1s): should appear in the PostgreSQL log
--     thanks to log_min_duration_statement = 1000
SELECT pg_sleep(1.5), 'slow query test';

-- ====================================================== 5. WRITE PATHS
-- 5a. Place an order atomically (stock check + order + items + payment)
BEGIN;
UPDATE inventory SET quantity = quantity - 2, updated_at = now()
 WHERE product_id = 10 AND quantity >= 2;          -- 0 rows = out of stock -> ROLLBACK
WITH o AS (
  INSERT INTO orders (customer_id, status, created_at, total)
  SELECT 1, 'paid', now(), price * 2 FROM products WHERE product_id = 10
  RETURNING order_id, total
), i AS (
  INSERT INTO order_items (order_id, line_no, product_id, quantity, unit_price)
  SELECT o.order_id, 1, 10, 2, o.total / 2 FROM o
)
INSERT INTO payments (order_id, method, amount, paid_at)
SELECT order_id, 'card', total, now() FROM o RETURNING order_id;
COMMIT;

-- 5b. Constraint violation must be rejected (negative stock)
UPDATE inventory SET quantity = -1 WHERE product_id = 1;   -- expect ERROR: check constraint

-- 5c. Row lock: run in two sessions to observe blocking
-- Session A: BEGIN; SELECT * FROM inventory WHERE product_id = 1 FOR UPDATE;
-- Session B: UPDATE inventory SET quantity = quantity + 1 WHERE product_id = 1;   -- waits
-- Watch:     SELECT pid, state, wait_event_type, query FROM pg_stat_activity WHERE datname = 'appdb';

-- ========================================================== 6. CLEANUP
-- DROP TABLE IF EXISTS repl_probe;
-- DROP SCHEMA shop CASCADE;
