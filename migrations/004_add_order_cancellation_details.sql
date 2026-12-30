BEGIN;

SET LOCAL search_path = public;

DO $$
BEGIN
    IF to_regclass('public.orders') IS NULL THEN
        RAISE EXCEPTION 'Required Buddy orders table is missing; validate schema manually before applying migration 004';
    END IF;
END $$;

ALTER TABLE public.orders
    ADD COLUMN IF NOT EXISTS cancellation_reason VARCHAR(500),
    ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMP;

COMMIT;
