-- =====================================================================
-- Test dataset: "shop" schema (customers, products, orders, items...)
-- Run on the PRIMARY (directly or through Pgpool, writes go to primary):
--   psql -h 192.168.10.13 -p 9999 -U app_user -d appdb -f 01_test_dataset.sql
-- Re-runnable: drops and recreates the schema.
-- Adjust volumes below (defaults ≈ 2M rows, ~300 MB, 1-2 min).
-- =====================================================================
\set n_customers 100000
\set n_products  5000
\set n_orders    500000
\timing on
\set ON_ERROR_STOP on

DROP SCHEMA IF EXISTS shop CASCADE;
CREATE SCHEMA shop;
SET search_path = shop;
SELECT setseed(0.42);   -- reproducible data

-- ---------------------------------------------------------------- tables
CREATE TABLE regions (
    region_id   smallint PRIMARY KEY,
    name        text NOT NULL
);

CREATE TABLE customers (
    customer_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email       text NOT NULL UNIQUE,
    full_name   text NOT NULL,
    region_id   smallint NOT NULL REFERENCES regions,
    is_active   boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL
);

CREATE TABLE categories (
    category_id smallint PRIMARY KEY,
    name        text NOT NULL
);

CREATE TABLE products (
    product_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sku         text NOT NULL UNIQUE,
    name        text NOT NULL,
    category_id smallint NOT NULL REFERENCES categories,
    price       numeric(10,2) NOT NULL CHECK (price > 0),
    attributes  jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE inventory (
    product_id  bigint PRIMARY KEY REFERENCES products,
    quantity    integer NOT NULL CHECK (quantity >= 0),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE orders (
    order_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL REFERENCES customers,
    status      text NOT NULL CHECK (status IN ('pending','paid','shipped','delivered','cancelled')),
    created_at  timestamptz NOT NULL,
    total       numeric(12,2) NOT NULL DEFAULT 0
);

CREATE TABLE order_items (
    order_id    bigint NOT NULL REFERENCES orders ON DELETE CASCADE,
    line_no     smallint NOT NULL,
    product_id  bigint NOT NULL REFERENCES products,
    quantity    smallint NOT NULL CHECK (quantity > 0),
    unit_price  numeric(10,2) NOT NULL,
    PRIMARY KEY (order_id, line_no)
);

CREATE TABLE payments (
    payment_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id    bigint NOT NULL REFERENCES orders,
    method      text NOT NULL,
    amount      numeric(12,2) NOT NULL,
    paid_at     timestamptz NOT NULL
);

-- ------------------------------------------------------------------ data
INSERT INTO regions VALUES
 (1,'North'),(2,'South'),(3,'East'),(4,'West'),(5,'Center'),(6,'Overseas');

INSERT INTO categories VALUES
 (1,'Electronics'),(2,'Books'),(3,'Home'),(4,'Clothing'),(5,'Sports'),
 (6,'Toys'),(7,'Beauty'),(8,'Grocery'),(9,'Garden'),(10,'Office');

INSERT INTO customers (email, full_name, region_id, is_active, created_at)
SELECT 'user' || g || '@example.com',
       (ARRAY['Alex','Sam','Nora','Yanis','Lina','Omar','Sara','Adam','Ines','Karim'])[1 + g % 10]
         || ' ' || (ARRAY['Martin','Benali','Smith','Haddad','Rossi','Garcia','Meyer','Khan'])[1 + (g / 10) % 8],
       1 + (random() * 5)::int,
       random() > 0.05,
       now() - random() * interval '3 years'
FROM generate_series(1, :n_customers) g;

INSERT INTO products (sku, name, category_id, price, attributes)
SELECT 'SKU-' || lpad(g::text, 6, '0'),
       'Product ' || g,
       1 + (g % 10),
       round((5 + random() * 495)::numeric, 2),
       jsonb_build_object('color', (ARRAY['red','blue','black','white','green'])[1 + g % 5],
                          'weight_kg', round((random() * 10)::numeric, 1),
                          'featured', random() < 0.1)
FROM generate_series(1, :n_products) g;

INSERT INTO inventory (product_id, quantity)
SELECT product_id, (random() * 500)::int FROM products;

-- skewed dates (more recent orders) and skewed customers (some buy a lot)
INSERT INTO orders (customer_id, status, created_at)
SELECT 1 + floor(power(random(), 2) * :n_customers)::bigint,
       CASE WHEN r < 0.05 THEN 'pending' WHEN r < 0.15 THEN 'paid'
            WHEN r < 0.30 THEN 'shipped' WHEN r < 0.95 THEN 'delivered'
            ELSE 'cancelled' END,
       now() - power(random(), 2) * interval '2 years'
FROM (SELECT random() AS r FROM generate_series(1, :n_orders)) s;

-- 1 to 5 lines per order (~3 on average)
INSERT INTO order_items (order_id, line_no, product_id, quantity, unit_price)
SELECT o.order_id, l.line_no, p.product_id, 1 + (random() * 3)::int, p.price
FROM orders o
CROSS JOIN LATERAL generate_series(1, 1 + (o.order_id % 5)::int) AS l(line_no)
JOIN products p ON p.product_id = 1 + ((o.order_id * 7919 + l.line_no * 104729) % :n_products);

UPDATE orders o SET total = t.total
FROM (SELECT order_id, sum(quantity * unit_price) AS total FROM order_items GROUP BY order_id) t
WHERE t.order_id = o.order_id;

INSERT INTO payments (order_id, method, amount, paid_at)
SELECT order_id,
       (ARRAY['card','transfer','cash_on_delivery','wallet'])[1 + (order_id % 4)::int],
       total,
       created_at + random() * interval '2 days'
FROM orders WHERE status <> 'pending' AND status <> 'cancelled';

-- --------------------------------------------------------------- indexes
-- Deliberately NOT indexing orders.status / order_items.product_id,
-- so you can compare EXPLAIN plans before and after creating them.
CREATE INDEX ON orders (customer_id);
CREATE INDEX ON orders (created_at);
CREATE INDEX ON payments (order_id);
CREATE INDEX ON customers (region_id);
CREATE INDEX ON products USING gin (attributes);

-- --------------------------------------------------------------- reporting view
CREATE VIEW v_daily_sales AS
SELECT date_trunc('day', created_at)::date AS day,
       count(*)                            AS orders,
       sum(total)                          AS revenue
FROM orders
WHERE status <> 'cancelled'
GROUP BY 1;

ANALYZE shop.regions, shop.customers, shop.categories, shop.products, shop.inventory, shop.orders, shop.order_items, shop.payments;

-- --------------------------------------------------------------- summary
SELECT relname AS table_name, n_live_tup AS rows,
       pg_size_pretty(pg_total_relation_size(relid)) AS size
FROM pg_stat_user_tables WHERE schemaname = 'shop'
ORDER BY pg_total_relation_size(relid) DESC;
