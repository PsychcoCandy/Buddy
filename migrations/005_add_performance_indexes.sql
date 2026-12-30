BEGIN;

SET LOCAL search_path = public;

DO $$
BEGIN
    IF to_regclass('public.orders') IS NULL
       OR to_regclass('public.order_items') IS NULL
       OR to_regclass('public.products') IS NULL
       OR to_regclass('public.shopping_carts') IS NULL THEN
        RAISE EXCEPTION 'Required Buddy tables are missing; validate schema manually before applying migration 005';
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS ix_orders_shop_created_at
    ON public.orders (shop_id, created_at);

CREATE INDEX IF NOT EXISTS ix_orders_shop_status_created_at
    ON public.orders (shop_id, status, created_at);

CREATE INDEX IF NOT EXISTS ix_orders_customer_id
    ON public.orders (customer_id);

CREATE INDEX IF NOT EXISTS ix_order_items_order_id
    ON public.order_items (order_id);

CREATE INDEX IF NOT EXISTS ix_order_items_product_id
    ON public.order_items (product_id);

CREATE INDEX IF NOT EXISTS ix_products_shop_active
    ON public.products (shop_id, active, category, name);

CREATE INDEX IF NOT EXISTS ix_shopping_carts_updated_at
    ON public.shopping_carts (updated_at);

COMMIT;
