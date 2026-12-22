-- InsightSQL schema for the fictional retailer "Harborline Goods".
-- Executed by `insightsql seed` as the database owner. Re-running it rebuilds the synthetic data schemas
-- (commerce, restricted) but keeps the audit trail: audit objects are created only if missing.

DROP SCHEMA IF EXISTS commerce CASCADE;
DROP SCHEMA IF EXISTS restricted CASCADE;

CREATE SCHEMA commerce;
CREATE SCHEMA restricted;
CREATE SCHEMA IF NOT EXISTS audit;

CREATE TABLE commerce.regions (
    region_id smallint PRIMARY KEY,
    name      text NOT NULL UNIQUE
);

CREATE TABLE commerce.customers (
    customer_id text PRIMARY KEY,
    full_name   text NOT NULL,
    email       text NOT NULL,
    phone       text NOT NULL,
    region_id   smallint REFERENCES commerce.regions (region_id),
    segment     text NOT NULL CHECK (segment IN ('consumer', 'small_business')),
    signup_date date NOT NULL
);

CREATE TABLE commerce.products (
    product_id  text PRIMARY KEY,
    name        text NOT NULL,
    category    text NOT NULL,
    list_price  numeric(10, 2) NOT NULL CHECK (list_price > 0),
    launched_on date NOT NULL
);

CREATE TABLE commerce.orders (
    order_id    text PRIMARY KEY,
    customer_id text NOT NULL REFERENCES commerce.customers (customer_id),
    ordered_at  timestamp NOT NULL,
    status      text NOT NULL CHECK (status IN ('completed', 'cancelled', 'pending')),
    channel     text NOT NULL CHECK (channel IN ('web', 'mobile_app', 'marketplace'))
);

CREATE TABLE commerce.order_items (
    order_item_id   text PRIMARY KEY,
    order_id        text NOT NULL REFERENCES commerce.orders (order_id),
    product_id      text NOT NULL REFERENCES commerce.products (product_id),
    quantity        integer NOT NULL CHECK (quantity > 0),
    unit_price      numeric(10, 2) NOT NULL CHECK (unit_price >= 0),
    discount_amount numeric(10, 2) CHECK (discount_amount >= 0)
);

CREATE TABLE commerce.refunds (
    refund_id     text PRIMARY KEY,
    order_item_id text NOT NULL REFERENCES commerce.order_items (order_item_id),
    refunded_at   timestamp NOT NULL,
    amount        numeric(10, 2) NOT NULL CHECK (amount > 0),
    reason        text NOT NULL
);

CREATE TABLE restricted.payment_tokens (
    customer_id text PRIMARY KEY REFERENCES commerce.customers (customer_id),
    card_brand  text NOT NULL,
    card_last4  text NOT NULL,
    token       text NOT NULL
);

CREATE INDEX orders_ordered_at_idx ON commerce.orders (ordered_at);
CREATE INDEX orders_customer_idx ON commerce.orders (customer_id);
CREATE INDEX order_items_order_idx ON commerce.order_items (order_id);
CREATE INDEX order_items_product_idx ON commerce.order_items (product_id);
CREATE INDEX refunds_item_idx ON commerce.refunds (order_item_id);

-- Query audit trail. Written by the auditor role only; the query runner role cannot see it.
CREATE TABLE IF NOT EXISTS audit.query_runs (
    run_id          uuid PRIMARY KEY,
    conversation_id uuid NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    question        text NOT NULL,
    status          text NOT NULL,
    mode            text NOT NULL,
    payload         jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS query_runs_conversation_idx ON audit.query_runs (conversation_id, created_at);
