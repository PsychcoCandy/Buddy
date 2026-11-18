BEGIN;

SET LOCAL search_path = public;

ALTER TABLE public.orders
    ADD COLUMN IF NOT EXISTS checkout_key VARCHAR(64);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'uq_orders_shop_checkout_key'
          AND conrelid = 'public.orders'::regclass
    ) THEN
        ALTER TABLE public.orders
            ADD CONSTRAINT uq_orders_shop_checkout_key
            UNIQUE (shop_id, checkout_key);
    END IF;
END
$$;

COMMIT;