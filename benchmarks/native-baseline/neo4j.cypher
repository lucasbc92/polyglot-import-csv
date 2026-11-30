// Carga do cenário e-commerce no Neo4j com LOAD CSV, a importação nativa de um servidor no
// ar (o neo4j-admin import exige um banco novo, parado). Os nós e as arestas são declarados
// em Cypher escrito à mão, com MERGE sobre as chaves.
CREATE CONSTRAINT product_key IF NOT EXISTS FOR (p:Product) REQUIRE p.product_id IS UNIQUE;
CREATE CONSTRAINT user_key IF NOT EXISTS FOR (u:User) REQUIRE u.user_id IS UNIQUE;
LOAD CSV WITH HEADERS FROM 'file:///ecommerce_stock.csv' AS r
CALL (r) {
  MERGE (p:Product {product_id: toInteger(r.product_id)})
  ON CREATE SET p.product_name = r.product_name, p.product_brand = r.product_brand
} IN TRANSACTIONS OF 2048 ROWS;
LOAD CSV WITH HEADERS FROM 'file:///ecommerce_purchase.csv' AS r
CALL (r) {
  MERGE (u:User {user_id: r.user_id})
  ON CREATE SET u.user_name = r.user_name, u.user_email = r.user_email
} IN TRANSACTIONS OF 2048 ROWS;
LOAD CSV WITH HEADERS FROM 'file:///ecommerce_purchase.csv' AS r
CALL (r) {
  MATCH (u:User {user_id: r.user_id})
  MATCH (p:Product {product_id: toInteger(r.product_id)})
  MERGE (u)-[e:PURCHASED {order_number: r.order_number}]->(p)
  SET e.quantity = toInteger(r.quantity), e.price = toFloat(r.price),
      e.rating = toInteger(r.rating)
} IN TRANSACTIONS OF 2048 ROWS;
