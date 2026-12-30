BEGIN;

SET LOCAL search_path = public;

DO $$
BEGIN
    IF to_regclass('public.orders') IS NULL
       OR to_regclass('public.order_items') IS NULL
       OR to_regclass('public.checkout_contexts') IS NULL THEN
        RAISE EXCEPTION 'Required Buddy tables are missing; validate schema manually before applying migration 003';
    END IF;
END $$;

ALTER TABLE public.orders
    ADD COLUMN IF NOT EXISTS fulfillment_type VARCHAR(20),
    ADD COLUMN IF NOT EXISTS delivery_address VARCHAR(500),
    ADD COLUMN IF NOT EXISTS customer_name VARCHAR(100);

UPDATE public.orders AS o
SET customer_name = c.name
FROM public.customers AS c
WHERE o.customer_id = c.id
  AND o.customer_name IS NULL;

ALTER TABLE public.orders
    ALTER COLUMN customer_name SET NOT NULL;

ALTER TABLE public.order_items
    ADD COLUMN IF NOT EXISTS product_name VARCHAR(100);

UPDATE public.order_items AS oi
SET product_name = p.name
FROM public.products AS p
WHERE oi.product_id = p.id
  AND oi.product_name IS NULL;

ALTER TABLE public.order_items
    ALTER COLUMN product_name SET NOT NULL;

ALTER TABLE public.checkout_contexts
    ADD COLUMN IF NOT EXISTS price_fingerprint CHAR(64),
    ADD COLUMN IF NOT EXISTS quoted_prices TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'ck_orders_fulfillment_type'
          AND conrelid = 'public.orders'::regclass
    ) THEN
        ALTER TABLE public.orders
            ADD CONSTRAINT ck_orders_fulfillment_type
            CHECK (fulfillment_type IS NULL OR fulfillment_type IN ('delivery', 'pickup'));
    END IF;
END $$;

-- Existing naive timestamp columns across Buddy tables are intentionally left
-- unconverted here. Confirm the historical server time zone before running any
-- separate one-time conversion to UTC.

COMMIT;
