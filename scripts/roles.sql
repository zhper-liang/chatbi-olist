-- Read-only analytical role (`agent_ro`) and full-coverage PostgreSQL native RLS policies.
-- Strictly adheres to SSOT Section 7.3.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_ro') THEN
        CREATE ROLE agent_ro LOGIN PASSWORD 'agent_ro';
    ELSE
        ALTER ROLE agent_ro LOGIN PASSWORD 'agent_ro';
    END IF;
END
$$;

-- Hard role-level resource & read-only guardrails
ALTER ROLE agent_ro SET default_transaction_read_only = on;
ALTER ROLE agent_ro SET statement_timeout = '15s';
ALTER ROLE agent_ro SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE agent_ro SET work_mem = '64MB';
ALTER ROLE agent_ro CONNECTION LIMIT 30;

-- Schema and object privileges: ONLY dw (and underlying olist for security_invoker views), ZERO on app
REVOKE ALL ON SCHEMA app FROM agent_ro;
REVOKE ALL ON SCHEMA app FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM agent_ro;
REVOKE CREATE ON SCHEMA dw FROM agent_ro;
REVOKE CREATE ON SCHEMA olist FROM agent_ro;

GRANT USAGE ON SCHEMA dw, olist TO agent_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA dw, olist TO agent_ro;
GRANT EXECUTE ON FUNCTION dw.sim_now() TO agent_ro;

ALTER DEFAULT PRIVILEGES IN SCHEMA dw GRANT SELECT ON TABLES TO agent_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA olist GRANT SELECT ON TABLES TO agent_ro;

-- Composite index supporting fast RLS EXISTS subqueries
CREATE INDEX IF NOT EXISTS idx_order_items_order_seller
    ON olist.order_items(order_id, seller_id);

-- Full-coverage native RLS:
-- When app.seller_id is unset or '' (admin / analyst), all rows pass.
-- When app.seller_id is set (seller), all 4 dw.* views strictly isolate that seller's data.

ALTER TABLE olist.order_items ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS seller_scope_items ON olist.order_items;
CREATE POLICY seller_scope_items ON olist.order_items
    FOR SELECT TO agent_ro
    USING (
        COALESCE(current_setting('app.seller_id', true), '') = ''
        OR seller_id = current_setting('app.seller_id', true)
    );

ALTER TABLE olist.orders ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS seller_scope_orders ON olist.orders;
CREATE POLICY seller_scope_orders ON olist.orders
    FOR SELECT TO agent_ro
    USING (
        COALESCE(current_setting('app.seller_id', true), '') = ''
        OR EXISTS (
            SELECT 1 FROM olist.order_items oi
            WHERE oi.order_id = orders.order_id
              AND oi.seller_id = current_setting('app.seller_id', true)
        )
    );

ALTER TABLE olist.order_payments ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS seller_scope_payments ON olist.order_payments;
CREATE POLICY seller_scope_payments ON olist.order_payments
    FOR SELECT TO agent_ro
    USING (
        COALESCE(current_setting('app.seller_id', true), '') = ''
        OR EXISTS (
            SELECT 1 FROM olist.order_items oi
            WHERE oi.order_id = order_payments.order_id
              AND oi.seller_id = current_setting('app.seller_id', true)
        )
    );

ALTER TABLE olist.order_reviews ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS seller_scope_reviews ON olist.order_reviews;
CREATE POLICY seller_scope_reviews ON olist.order_reviews
    FOR SELECT TO agent_ro
    USING (
        COALESCE(current_setting('app.seller_id', true), '') = ''
        OR EXISTS (
            SELECT 1 FROM olist.order_items oi
            WHERE oi.order_id = order_reviews.order_id
              AND oi.seller_id = current_setting('app.seller_id', true)
        )
    );

ALTER TABLE olist.review_tags ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS seller_scope_review_tags ON olist.review_tags;
CREATE POLICY seller_scope_review_tags ON olist.review_tags
    FOR SELECT TO agent_ro
    USING (
        COALESCE(current_setting('app.seller_id', true), '') = ''
        OR EXISTS (
            SELECT 1 FROM olist.order_items oi
            WHERE oi.order_id = review_tags.order_id
              AND oi.seller_id = current_setting('app.seller_id', true)
        )
    );

ALTER TABLE olist.sellers ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS seller_scope_sellers ON olist.sellers;
CREATE POLICY seller_scope_sellers ON olist.sellers
    FOR SELECT TO agent_ro
    USING (
        COALESCE(current_setting('app.seller_id', true), '') = ''
        OR seller_id = current_setting('app.seller_id', true)
    );
