-- Carga do cenário e-commerce no PostgreSQL com o importador nativo (COPY).
-- O COPY só carrega o CSV como ele é; projeção, conversão de tipos, eliminação de
-- duplicatas e chaves estrangeiras ficam a cargo de SQL escrito à mão.
\set ON_ERROR_STOP on
CREATE TABLE stg_stock (
  "timestamp" text, user_id text, user_name text, user_email text, street text,
  neighborhood text, state text, country text, zip_code text, product_id text,
  product_name text, product_variant text, product_brand text, product_description text,
  product_image text, category_id text, category_name text, quantity_available text,
  price text, last_restock_date text);
COPY stg_stock FROM '/tmp/ecommerce_stock.csv' WITH (FORMAT csv, HEADER true);
CREATE TABLE stg_purchase (
  "timestamp" text, user_id text, user_name text, user_email text, street text,
  neighborhood text, state text, country text, zip_code text, order_number text,
  order_date text, order_status text, traded_with text, trader_street text,
  trader_neighborhood text, trader_state text, trader_country text, trader_zip_code text,
  comment text, rating text, payment_method text, quantity text, product_id text,
  product_name text, product_variant text, product_brand text, product_description text,
  product_image text, category_id text, category_name text, quantity_available text,
  price text, last_restock_date text);
COPY stg_purchase FROM '/tmp/ecommerce_purchase.csv' WITH (FORMAT csv, HEADER true);

CREATE TABLE categories (category_id BIGINT PRIMARY KEY, category_name TEXT);
INSERT INTO categories
  SELECT DISTINCT ON (category_id::bigint) category_id::bigint, category_name FROM stg_stock;
CREATE TABLE products (product_id BIGINT PRIMARY KEY, product_name TEXT, product_variant TEXT,
  product_brand TEXT, category_id BIGINT, price NUMERIC(14,2));
INSERT INTO products
  SELECT DISTINCT ON (product_id::bigint) product_id::bigint, product_name, product_variant,
         product_brand, category_id::bigint, price::numeric(14,2) FROM stg_stock;
CREATE TABLE inventory (product_id BIGINT PRIMARY KEY, quantity_available BIGINT,
  last_restock_date TIMESTAMPTZ, price NUMERIC(14,2));
INSERT INTO inventory
  SELECT DISTINCT ON (product_id::bigint) product_id::bigint, quantity_available::bigint,
         last_restock_date::timestamptz, price::numeric(14,2) FROM stg_stock;
CREATE TABLE orders (order_number TEXT PRIMARY KEY, user_id TEXT, order_date TIMESTAMPTZ,
  order_status TEXT, payment_method TEXT, quantity BIGINT, product_id BIGINT,
  price NUMERIC(14,2), comment TEXT, rating BIGINT);
INSERT INTO orders
  SELECT DISTINCT ON (order_number) order_number, user_id, order_date::timestamptz,
         order_status, payment_method, quantity::bigint, product_id::bigint,
         price::numeric(14,2), comment, rating::bigint FROM stg_purchase;
ALTER TABLE products ADD FOREIGN KEY (category_id) REFERENCES categories (category_id);
ALTER TABLE orders ADD FOREIGN KEY (product_id) REFERENCES products (product_id);
DROP TABLE stg_stock, stg_purchase;
