BEGIN;

-- This V1 migration is intentionally for Buddy's production schema only.
-- Make the target explicit so a caller with a changed search_path cannot
-- inspect one schema and create tables in another.
SET LOCAL search_path = public;

DO $$
BEGIN
    IF to_regclass('public.shopping_carts') IS NOT NULL
       OR to_regclass('public.shopping_cart_items') IS NOT NULL
       OR to_regclass('public.checkout_contexts') IS NOT NULL THEN
        RAISE EXCEPTION 'Buddy server-side cart tables already exist; validate schema manually before applying migration 002';
    END IF;
END $$;

CREATE TABLE shopping_carts (
    cart_id VARCHAR(64) PRIMARY KEY,
    shop_id INTEGER NOT NULL REFERENCES shops(id),
    browser_id VARCHAR(64) NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0 CONSTRAINT ck_shopping_carts_revision_nonnegative CHECK (revision >= 0),
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    CONSTRAINT uq_carts_shop_browser UNIQUE (shop_id, browser_id)
);

CREATE INDEX ix_shopping_carts_shop_cart
    ON shopping_carts (shop_id, cart_id);

CREATE TABLE shopping_cart_items (
    id SERIAL PRIMARY KEY,
    cart_id VARCHAR(64) NOT NULL REFERENCES shopping_carts(cart_id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity_grams INTEGER NOT NULL CONSTRAINT ck_cart_items_quantity_positive CHECK (quantity_grams > 0),
    CONSTRAINT uq_cart_items_cart_product UNIQUE (cart_id, product_id)
);

CREATE TABLE checkout_contexts (
    checkout_key VARCHAR(64) PRIMARY KEY,
    shop_id INTEGER NOT NULL REFERENCES shops(id),
    cart_id VARCHAR(64) NOT NULL REFERENCES shopping_carts(cart_id),
    cart_revision INTEGER NOT NULL CONSTRAINT ck_checkout_contexts_revision_nonnegative CHECK (cart_revision >= 0),
    cart_fingerprint CHAR(64) NOT NULL,
    status VARCHAR(20) NOT NULL CONSTRAINT ck_checkout_contexts_status CHECK (status IN ('active', 'invalidated', 'completed')),
    order_id INTEGER UNIQUE REFERENCES orders(id),
    created_at TIMESTAMP NOT NULL,
    invalidated_at TIMESTAMP,
    completed_at TIMESTAMP,
    CONSTRAINT uq_checkout_contexts_cart_revision
        UNIQUE (shop_id, cart_id, cart_revision)
);

CREATE INDEX ix_checkout_contexts_cart_status_revision
    ON checkout_contexts (cart_id, status, cart_revision);

COMMIT;
