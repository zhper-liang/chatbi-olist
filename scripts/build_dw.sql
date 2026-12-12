-- Data Warehouse (`dw`) schema: SECURITY DEFINER sim_now() + 4 pre-aggregated security_invoker views.
-- Strictly adheres to SSOT Section 7.2 (anti fan-out grain guarantees & simulation clock replay).

CREATE SCHEMA IF NOT EXISTS dw;

CREATE OR REPLACE FUNCTION dw.sim_now()
RETURNS TIMESTAMP
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = app, pg_catalog
AS $$
    SELECT COALESCE(
        (SELECT sim_now FROM app.sim_clock WHERE id = 1),
        TIMESTAMP '2018-08-31 23:59:59'
    );
$$;

-- 1. dw.order_detail: STRICTLY 1 row per order_id (pre-aggregated payments & reviews, no fan-out)
CREATE OR REPLACE VIEW dw.order_detail
WITH (security_invoker = true) AS
SELECT
    o.order_id,
    c.customer_unique_id,
    c.customer_state,
    o.order_status,
    o.order_purchase_timestamp AS purchase_ts,
    o.order_delivered_customer_date AS delivered_ts,
    o.order_estimated_delivery_date AS estimated_ts,
    CASE
        WHEN o.order_delivered_customer_date IS NOT NULL
         AND o.order_purchase_timestamp IS NOT NULL
        THEN EXTRACT(EPOCH FROM (o.order_delivered_customer_date - o.order_purchase_timestamp)) / 86400.0
        ELSE NULL
    END AS delivery_days,
    CASE
        WHEN o.order_delivered_customer_date IS NOT NULL
         AND o.order_estimated_delivery_date IS NOT NULL
        THEN EXTRACT(EPOCH FROM (o.order_delivered_customer_date - o.order_estimated_delivery_date)) / 86400.0
        ELSE NULL
    END AS delay_days,
    COALESCE(
        o.order_delivered_customer_date > o.order_estimated_delivery_date,
        FALSE
    ) AS is_late,
    COALESCE(pay.payment_total, 0::numeric) AS payment_total,
    COALESCE(pay.primary_payment_type, 'unknown') AS primary_payment_type,
    rev.review_score
FROM olist.orders o
JOIN olist.customers c ON c.customer_id = o.customer_id
LEFT JOIN (
    SELECT
        pt.order_id,
        SUM(pt.type_total) AS payment_total,
        (ARRAY_AGG(pt.payment_type ORDER BY pt.type_total DESC, pt.first_seq ASC, pt.payment_type ASC))[1] AS primary_payment_type
    FROM (
        SELECT
            order_id,
            payment_type,
            SUM(payment_value) AS type_total,
            MIN(payment_sequential) AS first_seq
        FROM olist.order_payments
        GROUP BY order_id, payment_type
    ) pt
    GROUP BY pt.order_id
) pay ON pay.order_id = o.order_id
LEFT JOIN (
    SELECT
        order_id,
        AVG(review_score::numeric) AS review_score
    FROM olist.order_reviews
    GROUP BY order_id
) rev ON rev.order_id = o.order_id
WHERE o.order_purchase_timestamp <= dw.sim_now();

-- 2. dw.order_item_detail: STRICTLY 1 row per (order_id, order_item_id)
CREATE OR REPLACE VIEW dw.order_item_detail
WITH (security_invoker = true) AS
SELECT
    oi.order_id,
    oi.order_item_id,
    c.customer_unique_id,
    c.customer_state,
    o.order_status,
    o.order_purchase_timestamp AS purchase_ts,
    o.order_delivered_customer_date AS delivered_ts,
    COALESCE(
        o.order_delivered_customer_date > o.order_estimated_delivery_date,
        FALSE
    ) AS is_late,
    oi.product_id,
    COALESCE(p.product_category_name, 'unknown') AS category_pt,
    COALESCE(cm.category_en, p.product_category_name, 'unknown') AS category_en,
    COALESCE(cm.category_cn, '未知类目') AS category_cn,
    oi.seller_id,
    s.seller_state,
    oi.price,
    oi.freight_value
FROM olist.order_items oi
JOIN olist.orders o ON o.order_id = oi.order_id
JOIN olist.customers c ON c.customer_id = o.customer_id
LEFT JOIN olist.products p ON p.product_id = oi.product_id
LEFT JOIN olist.category_map cm ON cm.category_pt = p.product_category_name
LEFT JOIN olist.sellers s ON s.seller_id = oi.seller_id
WHERE o.order_purchase_timestamp <= dw.sim_now();

-- 3. dw.review_detail: STRICTLY 1 row per review_pk (primary category & seller pre-aggregated per order)
CREATE OR REPLACE VIEW dw.review_detail
WITH (security_invoker = true) AS
SELECT
    r.id AS review_pk,
    r.review_id,
    r.order_id,
    r.review_score AS score,
    r.review_comment_title AS comment_title,
    r.review_comment_message AS comment_pt,
    rt.comment_zh,
    rt.topics,
    rt.sentiment,
    r.review_creation_date AS created_ts,
    o.order_purchase_timestamp AS purchase_ts,
    c.customer_state,
    COALESCE(primary_item.category_cn, '未知类目') AS category_cn,
    primary_item.seller_id,
    primary_item.seller_state
FROM olist.order_reviews r
LEFT JOIN olist.review_tags rt ON rt.review_pk = r.id
JOIN olist.orders o ON o.order_id = r.order_id
JOIN olist.customers c ON c.customer_id = o.customer_id
LEFT JOIN (
    SELECT DISTINCT ON (oi.order_id)
        oi.order_id,
        COALESCE(cm.category_cn, '未知类目') AS category_cn,
        oi.seller_id,
        s.seller_state
    FROM olist.order_items oi
    LEFT JOIN olist.products p ON p.product_id = oi.product_id
    LEFT JOIN olist.category_map cm ON cm.category_pt = p.product_category_name
    LEFT JOIN olist.sellers s ON s.seller_id = oi.seller_id
    ORDER BY oi.order_id, oi.price DESC NULLS LAST, oi.order_item_id ASC
) primary_item ON primary_item.order_id = r.order_id
WHERE o.order_purchase_timestamp <= dw.sim_now();

-- 4. dw.seller_detail: STRICTLY 1 row per seller_id
CREATE OR REPLACE VIEW dw.seller_detail
WITH (security_invoker = true) AS
SELECT
    s.seller_id,
    s.seller_state,
    s.seller_city
FROM olist.sellers s;
