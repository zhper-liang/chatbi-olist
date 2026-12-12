"""Clean and load all 9 Olist CSV datasets into `olist` schema, build `dw` views & RLS roles.

Handles all 4 documented Olist data pitfalls (SSOT Section 7.1):
1. `olist.geolocation`: deduplicate by `geolocation_zip_code_prefix`, averaging lat/lng.
2. `olist.order_reviews`: `id BIGSERIAL PRIMARY KEY` surrogate PK + PostgreSQL COPY CSV for embedded newlines/quotes.
3. `olist.products`: nullable `product_category_name` (~610 rows), LEFT JOIN `olist.category_map` + COALESCE `'未知类目'`.
4. `olist.review_tags`: empty table created upfront with `vector(1024)` so `dw.review_detail` is schema-stable from Phase 1.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import psycopg

from app.core.config import REPO_ROOT, get_settings

RAW_DIR = REPO_ROOT / "data" / "raw"
SCRIPTS_DIR = REPO_ROOT / "scripts"
CATEGORY_MAP_PATH = REPO_ROOT / "backend" / "app" / "semantic" / "category_map.json"

OLIST_DDL = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE SCHEMA IF NOT EXISTS olist;

DROP VIEW IF EXISTS dw.review_detail CASCADE;
DROP VIEW IF EXISTS dw.order_item_detail CASCADE;
DROP VIEW IF EXISTS dw.order_detail CASCADE;
DROP VIEW IF EXISTS dw.seller_detail CASCADE;

DROP TABLE IF EXISTS olist.review_tags CASCADE;
DROP TABLE IF EXISTS olist.order_reviews CASCADE;
DROP TABLE IF EXISTS olist.order_payments CASCADE;
DROP TABLE IF EXISTS olist.order_items CASCADE;
DROP TABLE IF EXISTS olist.orders CASCADE;
DROP TABLE IF EXISTS olist.products CASCADE;
DROP TABLE IF EXISTS olist.sellers CASCADE;
DROP TABLE IF EXISTS olist.customers CASCADE;
DROP TABLE IF EXISTS olist.geolocation CASCADE;
DROP TABLE IF EXISTS olist.category_map CASCADE;

CREATE TABLE olist.category_map (
    category_pt VARCHAR(128) PRIMARY KEY,
    category_en VARCHAR(128) NOT NULL,
    category_cn VARCHAR(128) NOT NULL
);

CREATE TABLE olist.customers (
    customer_id VARCHAR(50) PRIMARY KEY,
    customer_unique_id VARCHAR(50) NOT NULL,
    customer_zip_code_prefix VARCHAR(16),
    customer_city VARCHAR(128),
    customer_state VARCHAR(8) NOT NULL
);

CREATE TABLE olist.geolocation (
    geolocation_zip_code_prefix VARCHAR(16) PRIMARY KEY,
    geolocation_lat DOUBLE PRECISION,
    geolocation_lng DOUBLE PRECISION,
    geolocation_city VARCHAR(128),
    geolocation_state VARCHAR(8)
);

CREATE TABLE olist.sellers (
    seller_id VARCHAR(50) PRIMARY KEY,
    seller_zip_code_prefix VARCHAR(16),
    seller_city VARCHAR(128),
    seller_state VARCHAR(8) NOT NULL
);

CREATE TABLE olist.products (
    product_id VARCHAR(50) PRIMARY KEY,
    product_category_name VARCHAR(128),
    product_name_lenght INTEGER,
    product_description_lenght INTEGER,
    product_photos_qty INTEGER,
    product_weight_g INTEGER,
    product_length_cm INTEGER,
    product_height_cm INTEGER,
    product_width_cm INTEGER
);

CREATE TABLE olist.orders (
    order_id VARCHAR(50) PRIMARY KEY,
    customer_id VARCHAR(50) NOT NULL REFERENCES olist.customers(customer_id),
    order_status VARCHAR(32) NOT NULL,
    order_purchase_timestamp TIMESTAMP NOT NULL,
    order_approved_at TIMESTAMP,
    order_delivered_carrier_date TIMESTAMP,
    order_delivered_customer_date TIMESTAMP,
    order_estimated_delivery_date TIMESTAMP
);

CREATE TABLE olist.order_items (
    order_id VARCHAR(50) NOT NULL REFERENCES olist.orders(order_id),
    order_item_id INTEGER NOT NULL,
    product_id VARCHAR(50) NOT NULL REFERENCES olist.products(product_id),
    seller_id VARCHAR(50) NOT NULL REFERENCES olist.sellers(seller_id),
    shipping_limit_date TIMESTAMP,
    price NUMERIC(12, 2) NOT NULL,
    freight_value NUMERIC(12, 2) NOT NULL,
    PRIMARY KEY (order_id, order_item_id)
);

CREATE TABLE olist.order_payments (
    id BIGSERIAL PRIMARY KEY,
    order_id VARCHAR(50) NOT NULL REFERENCES olist.orders(order_id),
    payment_sequential INTEGER NOT NULL,
    payment_type VARCHAR(32) NOT NULL,
    payment_installments INTEGER NOT NULL,
    payment_value NUMERIC(12, 2) NOT NULL
);

-- Pitfall #2: review_id is NOT unique in raw Olist CSV, so use BIGSERIAL surrogate PK
CREATE TABLE olist.order_reviews (
    id BIGSERIAL PRIMARY KEY,
    review_id VARCHAR(50) NOT NULL,
    order_id VARCHAR(50) NOT NULL REFERENCES olist.orders(order_id),
    review_score SMALLINT NOT NULL,
    review_comment_title TEXT,
    review_comment_message TEXT,
    review_creation_date TIMESTAMP,
    review_answer_timestamp TIMESTAMP
);

-- Pitfall #4: create empty review_tags upfront so dw.review_detail is schema-stable from Phase 1
CREATE TABLE olist.review_tags (
    review_pk BIGINT PRIMARY KEY REFERENCES olist.order_reviews(id) ON DELETE CASCADE,
    order_id VARCHAR(50) NOT NULL,
    topics TEXT[],
    sentiment VARCHAR(16),
    comment_zh TEXT,
    comment_embedding vector(1024),
    tagged_at TIMESTAMPTZ
);
"""

OLIST_INDEXES = """
CREATE INDEX idx_customers_unique_id ON olist.customers(customer_unique_id);
CREATE INDEX idx_customers_state ON olist.customers(customer_state);
CREATE INDEX idx_orders_purchase_ts ON olist.orders(order_purchase_timestamp);
CREATE INDEX idx_orders_status ON olist.orders(order_status);
CREATE INDEX idx_orders_customer_id ON olist.orders(customer_id);
CREATE INDEX idx_order_items_seller ON olist.order_items(seller_id);
CREATE INDEX idx_order_items_product ON olist.order_items(product_id);
CREATE INDEX idx_order_items_order_seller ON olist.order_items(order_id, seller_id);
CREATE INDEX idx_order_payments_order_id ON olist.order_payments(order_id);
CREATE INDEX idx_order_reviews_order_id ON olist.order_reviews(order_id);
CREATE INDEX idx_order_reviews_review_id ON olist.order_reviews(review_id);
CREATE INDEX idx_order_reviews_score ON olist.order_reviews(review_score);
CREATE INDEX idx_products_category ON olist.products(product_category_name);
CREATE INDEX idx_review_tags_order_id ON olist.review_tags(order_id);
CREATE INDEX idx_review_tags_sentiment ON olist.review_tags(sentiment);
"""


def _copy_csv(cur: psycopg.Cursor, copy_sql: str, csv_path: Path) -> None:
    # Strip UTF-8 BOM if present while streaming raw bytes to COPY ... FORMAT csv
    with csv_path.open("rb") as f:
        head = f.read(3)
        if head != b"\xef\xbb\xbf":
            f.seek(0)
        with cur.copy(copy_sql) as copy:
            while chunk := f.read(1024 * 1024):
                copy.write(chunk)


def load_all() -> None:
    settings = get_settings()
    t0 = time.perf_counter()

    required_csvs = [
        "olist_customers_dataset.csv",
        "olist_geolocation_dataset.csv",
        "olist_order_items_dataset.csv",
        "olist_order_payments_dataset.csv",
        "olist_order_reviews_dataset.csv",
        "olist_orders_dataset.csv",
        "olist_products_dataset.csv",
        "olist_sellers_dataset.csv",
        "product_category_name_translation.csv",
    ]
    missing = [name for name in required_csvs if not (RAW_DIR / name).exists()]
    if missing:
        raise FileNotFoundError(f"Missing required Olist CSV files in {RAW_DIR}: {missing}")

    category_rows = json.loads(CATEGORY_MAP_PATH.read_text(encoding="utf-8"))

    with psycopg.connect(settings.psycopg_dsn) as conn, conn.cursor() as cur:
        print("[1/6] Creating `olist` schema & tables...")
        cur.execute(OLIST_DDL)

        print("[2/6] Loading `olist.category_map` (73 categories + unknown)...")
        cur.executemany(
            "INSERT INTO olist.category_map (category_pt, category_en, category_cn) "
            "VALUES (%s, %s, %s)",
            [(r["category_pt"], r["category_en"], r["category_cn"]) for r in category_rows],
        )

        print("[3/6] COPY loading CSVs into `olist.*`...")
        _copy_csv(
            cur,
            "COPY olist.customers (customer_id, customer_unique_id, customer_zip_code_prefix, "
            "customer_city, customer_state) FROM STDIN WITH (FORMAT csv, HEADER true)",
            RAW_DIR / "olist_customers_dataset.csv",
        )

        # Pitfall #1: geolocation deduplication via staging table + AVG(lat/lng)
        cur.execute("""
            CREATE TEMP TABLE _stg_geo (
                zip VARCHAR(16),
                lat DOUBLE PRECISION,
                lng DOUBLE PRECISION,
                city VARCHAR(128),
                state VARCHAR(8)
            ) ON COMMIT DROP
        """)
        _copy_csv(
            cur,
            "COPY _stg_geo FROM STDIN WITH (FORMAT csv, HEADER true)",
            RAW_DIR / "olist_geolocation_dataset.csv",
        )
        cur.execute("""
            INSERT INTO olist.geolocation (
                geolocation_zip_code_prefix, geolocation_lat, geolocation_lng,
                geolocation_city, geolocation_state
            )
            SELECT
                zip,
                AVG(lat),
                AVG(lng),
                MIN(city),
                MIN(state)
            FROM _stg_geo
            GROUP BY zip
        """)

        _copy_csv(
            cur,
            "COPY olist.sellers (seller_id, seller_zip_code_prefix, seller_city, seller_state) "
            "FROM STDIN WITH (FORMAT csv, HEADER true)",
            RAW_DIR / "olist_sellers_dataset.csv",
        )

        # Pitfall #3: products may have NULL product_category_name and float-formatted ints or blanks
        cur.execute("""
            CREATE TEMP TABLE _stg_products (
                product_id VARCHAR(50),
                product_category_name VARCHAR(128),
                product_name_lenght DOUBLE PRECISION,
                product_description_lenght DOUBLE PRECISION,
                product_photos_qty DOUBLE PRECISION,
                product_weight_g DOUBLE PRECISION,
                product_length_cm DOUBLE PRECISION,
                product_height_cm DOUBLE PRECISION,
                product_width_cm DOUBLE PRECISION
            ) ON COMMIT DROP
        """)
        _copy_csv(
            cur,
            "COPY _stg_products FROM STDIN WITH (FORMAT csv, HEADER true)",
            RAW_DIR / "olist_products_dataset.csv",
        )
        cur.execute("""
            INSERT INTO olist.products (
                product_id, product_category_name, product_name_lenght,
                product_description_lenght, product_photos_qty, product_weight_g,
                product_length_cm, product_height_cm, product_width_cm
            )
            SELECT
                product_id,
                NULLIF(TRIM(product_category_name), ''),
                product_name_lenght::INTEGER,
                product_description_lenght::INTEGER,
                product_photos_qty::INTEGER,
                product_weight_g::INTEGER,
                product_length_cm::INTEGER,
                product_height_cm::INTEGER,
                product_width_cm::INTEGER
            FROM _stg_products
        """)

        _copy_csv(
            cur,
            "COPY olist.orders (order_id, customer_id, order_status, order_purchase_timestamp, "
            "order_approved_at, order_delivered_carrier_date, order_delivered_customer_date, "
            "order_estimated_delivery_date) FROM STDIN WITH (FORMAT csv, HEADER true)",
            RAW_DIR / "olist_orders_dataset.csv",
        )

        _copy_csv(
            cur,
            "COPY olist.order_items (order_id, order_item_id, product_id, seller_id, "
            "shipping_limit_date, price, freight_value) FROM STDIN WITH (FORMAT csv, HEADER true)",
            RAW_DIR / "olist_order_items_dataset.csv",
        )

        _copy_csv(
            cur,
            "COPY olist.order_payments (order_id, payment_sequential, payment_type, "
            "payment_installments, payment_value) FROM STDIN WITH (FORMAT csv, HEADER true)",
            RAW_DIR / "olist_order_payments_dataset.csv",
        )

        # Pitfall #2: COPY FORMAT csv handles embedded newlines and escaped quotes cleanly
        _copy_csv(
            cur,
            "COPY olist.order_reviews (review_id, order_id, review_score, review_comment_title, "
            "review_comment_message, review_creation_date, review_answer_timestamp) "
            "FROM STDIN WITH (FORMAT csv, HEADER true)",
            RAW_DIR / "olist_order_reviews_dataset.csv",
        )

        print("[4/6] Building indexes & ANALYZE...")
        cur.execute(OLIST_INDEXES)

        print("[5/6] Applying scripts/build_dw.sql (dw.sim_now + 4 security_invoker views)...")
        cur.execute((SCRIPTS_DIR / "build_dw.sql").read_text(encoding="utf-8"))

        print("[6/6] Applying scripts/roles.sql (agent_ro + full-table native RLS)...")
        cur.execute((SCRIPTS_DIR / "roles.sql").read_text(encoding="utf-8"))

        conn.commit()

        # Verify exact row counts and grain guarantees
        checks = [
            ("olist.customers", "SELECT COUNT(*) FROM olist.customers"),
            ("olist.geolocation (dedup)", "SELECT COUNT(*) FROM olist.geolocation"),
            ("olist.sellers", "SELECT COUNT(*) FROM olist.sellers"),
            ("olist.products", "SELECT COUNT(*) FROM olist.products"),
            ("olist.products (NULL cat)", "SELECT COUNT(*) FROM olist.products WHERE product_category_name IS NULL"),
            ("olist.orders", "SELECT COUNT(*) FROM olist.orders"),
            ("olist.order_items", "SELECT COUNT(*) FROM olist.order_items"),
            ("olist.order_payments", "SELECT COUNT(*) FROM olist.order_payments"),
            ("olist.order_reviews", "SELECT COUNT(*) FROM olist.order_reviews"),
            ("olist.order_reviews (non-empty text)", "SELECT COUNT(*) FROM olist.order_reviews WHERE COALESCE(TRIM(review_comment_title), '') <> '' OR COALESCE(TRIM(review_comment_message), '') <> ''"),
            ("dw.order_detail", "SELECT COUNT(*) FROM dw.order_detail"),
            ("dw.order_item_detail", "SELECT COUNT(*) FROM dw.order_item_detail"),
            ("dw.review_detail", "SELECT COUNT(*) FROM dw.review_detail"),
            ("dw.seller_detail", "SELECT COUNT(*) FROM dw.seller_detail"),
        ]
        print("\n--- Load & Grain Verification ---")
        counts: dict[str, int] = {}
        for label, sql in checks:
            cur.execute(sql)
            cnt = int(cur.fetchone()[0])
            counts[label] = cnt
            print(f"  {label:38s}: {cnt:>10,d}")

        # Anti fan-out assertions: view row counts must NEVER exceed raw grain counts
        assert counts["dw.order_detail"] <= counts["olist.orders"], "dw.order_detail fan-out!"
        assert counts["dw.order_item_detail"] <= counts["olist.order_items"], "dw.order_item_detail fan-out!"
        assert counts["dw.review_detail"] <= counts["olist.order_reviews"], "dw.review_detail fan-out!"
        assert counts["dw.seller_detail"] == counts["olist.sellers"], "dw.seller_detail mismatch!"

        cur.execute("ANALYZE")
        conn.commit()

    elapsed = round(time.perf_counter() - t0, 2)
    print(f"\nOlist data, dw views, and RLS loaded successfully in {elapsed}s.")


if __name__ == "__main__":
    try:
        load_all()
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
