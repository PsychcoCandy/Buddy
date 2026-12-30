from web_app import app
from database import get_orders_by_customer_name


with app.app_context():

    orders = get_orders_by_customer_name(
        1,
        "ROY"
    )

    print("Matching orders:", len(orders))

    for order in orders:
        print(
            "Order:",
            order.order_number,
            "| Customer:",
            order.customer.name,
            "| Total:",
            order.total,
            "| Status:",
            order.status
        )