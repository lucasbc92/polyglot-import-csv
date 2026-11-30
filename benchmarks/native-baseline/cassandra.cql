-- Carga do cenário e-commerce no Cassandra com o COPY FROM do cqlsh. O COPY exige que as
-- colunas do CSV sejam as da tabela, na mesma ordem: as quatro fontes são antes reduzidas a
-- um CSV só, com as colunas da tabela (função activity_csv de run_native_baseline.py).
CREATE KEYSPACE IF NOT EXISTS ecommerce
  WITH replication = {'class': 'SimpleStrategy', 'replication_factor': 1};
CREATE TABLE ecommerce.user_activity_log (
  user_id text, event_time timestamp, event_type text, product_id bigint,
  order_number text, selected_product_id bigint, shopping_cart_id text,
  PRIMARY KEY ((user_id), event_time));
COPY ecommerce.user_activity_log (user_id, event_time, event_type, product_id, order_number,
  selected_product_id, shopping_cart_id) FROM '/tmp/activity.csv' WITH HEADER = true;
