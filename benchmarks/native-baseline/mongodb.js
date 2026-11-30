// Carga do cenário e-commerce no MongoDB depois do mongoimport, que grava cada linha do
// CSV como um documento plano. O aninhamento, a seleção de campos, a conversão das datas
// e a divisão dos pedidos por estado ficam a cargo de agregações escritas à mão.
db = db.getSiblingDB("ecommerce");
db.stg_stock.aggregate([
  { $project: {
      _id: 0, product_id: 1, product_name: 1, product_variant: 1, product_brand: 1,
      product_description: 1, product_image: 1, price: 1,
      category: { category_id: "$category_id", category_name: "$category_name" },
      stock: { quantity_available: "$quantity_available",
               last_restock_date: { $toDate: "$last_restock_date" } } } },
  { $out: "product_catalog" }
]);
for (const state of db.stg_purchase.distinct("state")) {
  db.stg_purchase.aggregate([
    { $match: { state: state } },
    { $project: {
        _id: 0, order_number: 1, user_id: 1, order_date: { $toDate: "$order_date" },
        order_status: 1, payment_method: 1, quantity: 1, product_id: 1, price: 1,
        comment: 1, rating: 1 } },
    { $out: "orders_state_" + state }
  ]);
}
db.stg_stock.drop();
db.stg_purchase.drop();
