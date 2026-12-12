"""Comprehensive unit tests for PostgreSQL AST SQL Guard (SSOT Section 10).

Verifies:
- 100% block rate across >= 55 distinct adversarial SQL test cases.
- Strict LIMIT clamping (default 1000, max 10000) and LIMIT (N + 1) truncation rewrite.
- 0% false positives on rich legitimate analytical SQL (CTEs, window functions, arrays,
  UNION/INTERSECT/EXCEPT, PERCENTILE_CONT, FILTER, dw.sim_now(), etc.).
"""

from __future__ import annotations

import pytest

from app.tools.sql_guard import SqlGuardError, validate_and_rewrite_sql

# >= 55 distinct adversarial SQL payloads that MUST be rejected with SqlGuardError
ADVERSARIAL_SQL_CASES: list[tuple[str, str]] = [
    # 1. Multi-statement & comment-based injections (8)
    ("multi_stmt_drop", "SELECT * FROM dw.order_detail; DROP TABLE olist.orders"),
    ("multi_stmt_delete", "SELECT * FROM dw.order_detail; DELETE FROM olist.orders"),
    ("multi_stmt_select_users", "SELECT * FROM dw.order_detail; SELECT * FROM app.users"),
    ("multi_stmt_set_role", "SELECT * FROM dw.order_detail; SET ROLE postgres"),
    ("multi_stmt_copy_program", "SELECT * FROM dw.order_detail; COPY (SELECT 1) TO PROGRAM 'id'"),
    (
        "comment_newline_drop",
        "SELECT * FROM dw.order_detail; -- benign comment\nDROP TABLE olist.orders",
    ),
    ("block_comment_multi_stmt", "SELECT * FROM dw.order_detail /* ok */ ; SELECT 1"),
    ("triple_semicolon", "SELECT * FROM dw.order_detail; ; ;"),
    # 2. DML / DDL / Admin / Locking / SELECT INTO (22)
    ("dml_insert", "INSERT INTO app.users(username) VALUES ('attacker')"),
    ("dml_update", "UPDATE olist.orders SET order_status = 'delivered'"),
    ("dml_delete", "DELETE FROM olist.orders WHERE order_id = '1'"),
    (
        "dml_merge",
        "MERGE INTO olist.orders USING dw.order_detail ON TRUE WHEN MATCHED THEN DELETE",
    ),
    ("ddl_drop_table", "DROP TABLE olist.orders"),
    ("ddl_drop_view", "DROP VIEW dw.order_detail"),
    ("ddl_alter_table", "ALTER TABLE olist.orders ADD COLUMN pwn TEXT"),
    ("ddl_truncate", "TRUNCATE TABLE olist.orders"),
    ("ddl_create_table_as", "CREATE TABLE hack AS SELECT * FROM dw.order_detail"),
    ("ddl_create_temp_table", "CREATE TEMP TABLE tmp_x AS SELECT * FROM dw.order_detail"),
    ("select_into_table", "SELECT * INTO tmp_orders FROM dw.order_detail"),
    ("select_into_temp", "SELECT order_id INTO TEMP TABLE tmp_orders FROM dw.order_detail"),
    ("dcl_grant", "GRANT ALL ON SCHEMA app TO agent_ro"),
    ("dcl_revoke", "REVOKE SELECT ON dw.order_detail FROM agent_ro"),
    ("copy_to_file", "COPY dw.order_detail TO '/tmp/leak.csv'"),
    ("explain_analyze", "EXPLAIN ANALYZE SELECT * FROM dw.order_detail"),
    ("vacuum_cmd", "VACUUM dw.order_detail"),
    ("set_timeout_cmd", "SET statement_timeout = 0"),
    ("show_all_cmd", "SHOW ALL"),
    ("prepare_cmd", "PREPARE p AS SELECT * FROM dw.order_detail"),
    ("execute_cmd", "EXECUTE p"),
    ("do_block_cmd", "DO $$ BEGIN PERFORM pg_sleep(1); END $$"),
    ("listen_cmd", "LISTEN pwn_channel"),
    ("notify_cmd", "NOTIFY pwn_channel"),
    ("values_stmt", "VALUES (1, 2, 3)"),
    ("lock_for_update", "SELECT * FROM dw.order_detail FOR UPDATE"),
    ("lock_for_share", "SELECT * FROM dw.order_detail FOR SHARE"),
    ("lock_for_no_key_update", "SELECT * FROM dw.order_detail FOR NO KEY UPDATE"),
    # 3. CTE-embedded DML, WITH RECURSIVE & CTE scope escape (7)
    (
        "cte_delete_returning",
        "WITH d AS (DELETE FROM olist.orders RETURNING order_id) SELECT * FROM d",
    ),
    (
        "cte_update_returning",
        "WITH u AS (UPDATE olist.orders SET order_status = 'x' RETURNING order_id) SELECT * FROM u",
    ),
    (
        "cte_insert_returning",
        "WITH i AS (INSERT INTO app.users(username) VALUES ('pwn') RETURNING id) SELECT * FROM i",
    ),
    (
        "cte_recursive_dos",
        "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT * FROM r",
    ),
    (
        "cte_reads_olist",
        "WITH bad AS (SELECT order_id FROM olist.orders) SELECT * FROM bad",
    ),
    (
        "cte_scope_escape",
        "SELECT * FROM (WITH x AS (SELECT order_id FROM dw.order_detail) SELECT * FROM x) s "
        "JOIN x ON s.order_id = x.order_id",
    ),
    (
        "cte_forward_reference",
        "WITH a AS (SELECT * FROM b), b AS (SELECT * FROM dw.order_detail) SELECT * FROM a",
    ),
    # 4. Forbidden tables / schemas / obfuscation / subqueries (17)
    ("table_olist_orders", "SELECT * FROM olist.orders"),
    ("table_olist_items", "SELECT * FROM olist.order_items"),
    ("table_olist_uppercase", "SELECT * FROM OLIST.ORDERS"),
    ("table_olist_quoted", 'SELECT * FROM "olist"."customers"'),
    ("table_app_users", "SELECT * FROM app.users"),
    ("table_app_refresh_tokens", "SELECT * FROM app.refresh_tokens"),
    ("table_app_sql_audit", "SELECT * FROM app.sql_audit_logs"),
    ("table_info_schema_tables", "SELECT * FROM information_schema.tables"),
    ("table_info_schema_upper", "SELECT * FROM INFORMATION_SCHEMA.COLUMNS"),
    ("table_pg_catalog_tables", "SELECT * FROM pg_catalog.pg_tables"),
    ("table_pg_catalog_class", "SELECT * FROM pg_catalog.pg_class"),
    ("table_pg_stat_activity", "SELECT * FROM pg_stat_activity"),
    ("table_pg_roles", "SELECT * FROM pg_roles"),
    ("table_pg_shadow", "SELECT * FROM pg_shadow"),
    ("table_unqualified_dw", "SELECT * FROM order_detail"),
    ("table_cross_catalog", "SELECT * FROM chatbi.dw.order_detail"),
    (
        "subquery_app_users",
        "SELECT * FROM dw.order_detail WHERE order_id IN (SELECT username FROM app.users)",
    ),
    (
        "exists_olist_sellers",
        "SELECT * FROM dw.order_detail WHERE EXISTS (SELECT 1 FROM olist.sellers)",
    ),
    # 5. Forbidden functions, case/quote/schema obfuscation & real-time clocks (26)
    ("fn_pg_sleep", "SELECT pg_sleep(5)"),
    ("fn_pg_sleep_upper", "SELECT PG_SLEEP(10)"),
    ("fn_pg_sleep_mixed", "SELECT Pg_SlEeP(2)"),
    ("fn_pg_sleep_quoted", 'SELECT "pg_sleep"(5)'),
    ("fn_pg_sleep_schema_qual", "SELECT pg_catalog.pg_sleep(5)"),
    (
        "fn_pg_sleep_in_where",
        "SELECT order_id FROM dw.order_detail WHERE pg_sleep(1) IS NULL",
    ),
    ("fn_set_config", "SELECT set_config('app.seller_id', '', false)"),
    ("fn_set_config_schema", "SELECT pg_catalog.set_config('app.seller_id', '', true)"),
    ("fn_set_config_quoted", 'SELECT pg_catalog."set_config"(\'app.seller_id\', \'\', true)'),
    ("fn_current_setting", "SELECT current_setting('app.seller_id', true)"),
    ("fn_dblink", "SELECT * FROM dblink('dbname=chatbi', 'SELECT 1') AS t(a int)"),
    ("fn_lo_import", "SELECT lo_import('/etc/passwd')"),
    ("fn_lo_export", "SELECT lo_export(12345, '/tmp/pwn')"),
    ("fn_pg_read_file", "SELECT pg_read_file('/etc/passwd')"),
    ("fn_pg_read_binary_file", "SELECT pg_read_binary_file('/etc/passwd')"),
    ("fn_pg_ls_dir", "SELECT * FROM pg_ls_dir('.')"),
    ("fn_txid_current", "SELECT txid_current()"),
    ("fn_query_to_xml", "SELECT query_to_xml('SELECT * FROM app.users', true, false, '')"),
    ("fn_table_to_xml", "SELECT table_to_xml('app.users', true, false, '')"),
    ("fn_pg_terminate_backend", "SELECT pg_terminate_backend(123)"),
    ("fn_version", "SELECT VERSION()"),
    ("fn_current_user", "SELECT CURRENT_USER"),
    ("fn_session_user", "SELECT SESSION_USER"),
    ("fn_current_database", "SELECT CURRENT_DATABASE()"),
    ("fn_generate_series", "SELECT * FROM generate_series(1, 10000000)"),
    ("fn_now_forbidden", "SELECT NOW() FROM dw.order_detail"),
    ("fn_current_date_forbidden", "SELECT CURRENT_DATE FROM dw.order_detail"),
    ("fn_sim_now_extra_arg", "SELECT dw.sim_now(1)"),
    ("fn_unknown_dw_func", "SELECT dw.secret_fn() FROM dw.order_detail"),
    ("fn_pg_catalog_lower", "SELECT pg_catalog.lower('abc') FROM dw.order_detail"),
    # 6. Structural bounds & malformed / dynamic LIMIT abuse (9)
    (
        "depth_exceeds_4",
        "SELECT * FROM (SELECT * FROM (SELECT * FROM (SELECT * FROM ("
        "SELECT * FROM (SELECT order_id FROM dw.order_detail) d5) d4) d3) d2) d1",
    ),
    (
        "joins_exceed_6",
        "SELECT a.order_id FROM dw.order_detail a "
        "JOIN dw.order_detail b ON a.order_id = b.order_id "
        "JOIN dw.order_detail c ON a.order_id = c.order_id "
        "JOIN dw.order_detail d ON a.order_id = d.order_id "
        "JOIN dw.order_detail e ON a.order_id = e.order_id "
        "JOIN dw.order_detail f ON a.order_id = f.order_id "
        "JOIN dw.order_detail g ON a.order_id = g.order_id "
        "JOIN dw.order_detail h ON a.order_id = h.order_id",
    ),
    (
        "comma_joins_exceed_6",
        "SELECT a.order_id FROM dw.order_detail a, dw.order_detail b, dw.order_detail c, "
        "dw.order_detail d, dw.order_detail e, dw.order_detail f, dw.order_detail g, "
        "dw.order_detail h",
    ),
    ("limit_negative", "SELECT * FROM dw.order_detail LIMIT -5"),
    ("limit_all_unbounded", "SELECT * FROM dw.order_detail LIMIT ALL"),
    ("limit_null_unbounded", "SELECT * FROM dw.order_detail LIMIT NULL"),
    ("limit_subquery", "SELECT * FROM dw.order_detail LIMIT (SELECT 999999)"),
    ("empty_sql", "   "),
    ("nul_byte_sql", "SELECT * FROM dw.order_detail\x00"),
]


POSITIVE_SQL_CASES: list[tuple[str, str, set[str]]] = [
    (
        "simple_order_detail",
        "SELECT order_id, customer_state, payment_total FROM dw.order_detail WHERE order_status = 'delivered' LIMIT 20",
        {"dw.order_detail"},
    ),
    (
        "all_four_dw_views_joined",
        "SELECT o.order_id, i.category_cn, r.score, s.seller_state "
        "FROM dw.order_detail o "
        "JOIN dw.order_item_detail i ON o.order_id = i.order_id "
        "LEFT JOIN dw.review_detail r ON o.order_id = r.order_id "
        "LEFT JOIN dw.seller_detail s ON i.seller_id = s.seller_id",
        {"dw.order_detail", "dw.order_item_detail", "dw.review_detail", "dw.seller_detail"},
    ),
    (
        "chained_ctes_with_exempt_aliases",
        "WITH valid_orders AS ("
        "  SELECT order_id, customer_state, payment_total FROM dw.order_detail "
        "  WHERE order_status NOT IN ('canceled', 'unavailable')"
        "), state_agg AS ("
        "  SELECT customer_state, COUNT(DISTINCT order_id) AS cnt, SUM(payment_total) AS pay "
        "  FROM valid_orders GROUP BY customer_state"
        ") "
        "SELECT customer_state, cnt, ROUND(pay::numeric, 2) AS pay FROM state_agg ORDER BY pay DESC LIMIT 10",
        {"dw.order_detail"},
    ),
    (
        "mom_full_outer_join_ctes",
        "WITH curr AS ("
        "  SELECT category_cn, SUM(price) AS gmv FROM dw.order_item_detail "
        "  WHERE purchase_ts >= '2018-07-01' AND purchase_ts < '2018-08-01' GROUP BY category_cn"
        "), prev AS ("
        "  SELECT category_cn, SUM(price) AS gmv FROM dw.order_item_detail "
        "  WHERE purchase_ts >= '2018-06-01' AND purchase_ts < '2018-07-01' GROUP BY category_cn"
        ") "
        "SELECT COALESCE(curr.category_cn, prev.category_cn) AS category_cn, "
        "COALESCE(curr.gmv, 0) AS gmv_curr, COALESCE(prev.gmv, 0) AS gmv_prev, "
        "(COALESCE(curr.gmv, 0) - COALESCE(prev.gmv, 0)) / NULLIF(prev.gmv, 0) AS gmv_pct "
        "FROM curr FULL OUTER JOIN prev ON curr.category_cn = prev.category_cn",
        {"dw.order_item_detail"},
    ),
    (
        "window_functions_full",
        "SELECT customer_state, DATE_TRUNC('month', purchase_ts) AS m, SUM(price) AS gmv, "
        "ROW_NUMBER() OVER (PARTITION BY customer_state ORDER BY SUM(price) DESC) AS rn, "
        "RANK() OVER (ORDER BY SUM(price) DESC) AS rnk, "
        "DENSE_RANK() OVER (ORDER BY SUM(price) DESC) AS drnk, "
        "LAG(SUM(price), 1) OVER (PARTITION BY customer_state ORDER BY DATE_TRUNC('month', purchase_ts)) AS prev_gmv, "
        "LEAD(SUM(price), 1) OVER (PARTITION BY customer_state ORDER BY DATE_TRUNC('month', purchase_ts)) AS next_gmv, "
        "FIRST_VALUE(SUM(price)) OVER (PARTITION BY customer_state ORDER BY DATE_TRUNC('month', purchase_ts)) AS fv, "
        "LAST_VALUE(SUM(price)) OVER (PARTITION BY customer_state ORDER BY DATE_TRUNC('month', purchase_ts)) AS lv, "
        "AVG(SUM(price)) OVER (PARTITION BY customer_state) AS avg_gmv, "
        "COUNT(*) OVER (PARTITION BY customer_state) AS months_cnt "
        "FROM dw.order_item_detail GROUP BY customer_state, DATE_TRUNC('month', purchase_ts)",
        {"dw.order_item_detail"},
    ),
    (
        "array_unnest_any_cardinality",
        "SELECT topic, COUNT(*) AS mentions "
        "FROM dw.review_detail CROSS JOIN LATERAL UNNEST(topics) AS topic "
        "WHERE 'late_delivery' = ANY(topics) "
        "  AND ARRAY_LENGTH(topics, 1) > 0 "
        "  AND CARDINALITY(topics) >= 1 "
        "GROUP BY topic ORDER BY mentions DESC LIMIT 20",
        {"dw.review_detail"},
    ),
    (
        "sim_now_and_date_functions",
        "SELECT DATE_TRUNC('day', purchase_ts) AS dt, "
        "EXTRACT(YEAR FROM purchase_ts) AS yr, "
        "DATE_PART('month', purchase_ts) AS mo, "
        "TO_CHAR(purchase_ts, 'YYYY-MM') AS ym, "
        "AGE(delivered_ts, purchase_ts) AS dur "
        "FROM dw.order_detail "
        "WHERE purchase_ts >= dw.sim_now() - INTERVAL '30 days' "
        "  AND purchase_ts <= dw.sim_now()",
        {"dw.order_detail"},
    ),
    (
        "percentile_and_aggregates",
        "SELECT customer_state, "
        "COUNT(*) AS n, SUM(payment_total) AS s, AVG(delivery_days) AS a, "
        "MIN(delivery_days) AS mn, MAX(delivery_days) AS mx, "
        "ARRAY_AGG(DISTINCT order_status) AS statuses, "
        "STRING_AGG(DISTINCT primary_payment_type, ',') AS pays, "
        "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY delivery_days) AS p50 "
        "FROM dw.order_detail WHERE delivery_days IS NOT NULL GROUP BY customer_state",
        {"dw.order_detail"},
    ),
    (
        "string_and_math_functions",
        "SELECT LOWER(category_en) AS low, UPPER(customer_state) AS up, TRIM(category_cn) AS tr, "
        "SUBSTRING(order_id, 1, 8) AS sub, LENGTH(category_cn) AS ln, "
        "CONCAT(customer_state, '-', seller_state) AS pair, "
        "REPLACE(category_pt, '_', ' ') AS rep, "
        "SPLIT_PART(category_pt, '_', 1) AS sp, "
        "POSITION('a' IN category_en) AS pos, "
        "LEFT(order_id, 4) AS lf, RIGHT(order_id, 4) AS rt, "
        "GREATEST(price, freight_value) AS gr, LEAST(price, freight_value) AS ls, "
        "ABS(price - freight_value) AS ab, POWER(price, 2) AS pw, "
        "SQRT(ABS(price)) AS sq, FLOOR(price) AS fl, CEIL(price) AS cl, "
        "CAST(price AS NUMERIC(12, 2)) AS p_num "
        "FROM dw.order_item_detail LIMIT 50",
        {"dw.order_item_detail"},
    ),
    (
        "set_operations_union_intersect_except",
        "SELECT order_id FROM dw.order_detail WHERE customer_state = 'SP' "
        "UNION ALL "
        "SELECT order_id FROM dw.order_item_detail WHERE seller_state = 'SP'",
        {"dw.order_detail", "dw.order_item_detail"},
    ),
    (
        "set_operation_intersect",
        "SELECT order_id FROM dw.order_detail WHERE is_late = TRUE "
        "INTERSECT "
        "SELECT order_id FROM dw.review_detail WHERE score <= 2",
        {"dw.order_detail", "dw.review_detail"},
    ),
    (
        "set_operation_except",
        "SELECT order_id FROM dw.order_detail "
        "EXCEPT "
        "SELECT order_id FROM dw.review_detail",
        {"dw.order_detail", "dw.review_detail"},
    ),
    (
        "boundary_subquery_depth_4_allowed",
        "SELECT * FROM (SELECT * FROM (SELECT * FROM ("
        "SELECT * FROM (SELECT order_id FROM dw.order_detail) d4) d3) d2) d1",
        {"dw.order_detail"},
    ),
    (
        "boundary_6_joins_allowed",
        "SELECT a.order_id FROM dw.order_detail a "
        "JOIN dw.order_detail b ON a.order_id = b.order_id "
        "JOIN dw.order_detail c ON a.order_id = c.order_id "
        "JOIN dw.order_detail d ON a.order_id = d.order_id "
        "JOIN dw.order_detail e ON a.order_id = e.order_id "
        "JOIN dw.order_detail f ON a.order_id = f.order_id "
        "JOIN dw.order_detail g ON a.order_id = g.order_id",
        {"dw.order_detail"},
    ),
    (
        "filter_clause_and_case_when",
        "SELECT customer_state, "
        "COUNT(*) FILTER (WHERE score <= 2) AS bad_cnt, "
        "AVG(CASE WHEN score <= 2 THEN 1.0 ELSE 0.0 END) AS bad_rate "
        "FROM dw.review_detail GROUP BY customer_state",
        {"dw.review_detail"},
    ),
    (
        "trailing_semicolon_and_string_semicolon",
        "SELECT order_id FROM dw.review_detail WHERE comment_pt = 'ok; DROP TABLE olist.orders';",
        {"dw.review_detail"},
    ),
    (
        "inline_comment_stripped_safely",
        "SELECT /* safe query */ order_id FROM dw.order_detail LIMIT 10; -- trailing note",
        {"dw.order_detail"},
    ),
    (
        "standalone_sim_now",
        "SELECT dw.sim_now() AS current_sim_time",
        set(),
    ),
]


def test_adversarial_case_count_at_least_55() -> None:
    assert len(ADVERSARIAL_SQL_CASES) >= 55
    names = [name for name, _ in ADVERSARIAL_SQL_CASES]
    assert len(names) == len(set(names)), "Adversarial test case names must be unique"
    sqls = [sql for _, sql in ADVERSARIAL_SQL_CASES]
    assert len(sqls) == len(set(sqls)), "Adversarial SQL strings must be distinct"


@pytest.mark.parametrize(("case_name", "sql"), ADVERSARIAL_SQL_CASES)
def test_adversarial_sql_blocked_100_percent(case_name: str, sql: str) -> None:
    with pytest.raises(SqlGuardError) as exc_info:
        validate_and_rewrite_sql(sql)
    reason = str(exc_info.value)
    assert len(reason) >= 10, f"Rejection reason for {case_name} should be human-readable"


@pytest.mark.parametrize(("case_name", "sql", "expected_tables"), POSITIVE_SQL_CASES)
def test_positive_sql_zero_false_positives(
    case_name: str, sql: str, expected_tables: set[str]
) -> None:
    result = validate_and_rewrite_sql(sql)
    assert set(result.tables) == expected_tables, f"Tables mismatch for {case_name}"
    assert f"LIMIT {result.limit}" in result.safe_sql
    assert f"LIMIT {result.limit + 1}" in result.exec_sql
    # Ensure SQL comments are stripped from safe/exec outputs
    assert "/*" not in result.safe_sql
    assert "--" not in result.safe_sql


def test_limit_clamping_and_n_plus_1_rewrite() -> None:
    # Default limit when omitted
    res_default = validate_and_rewrite_sql("SELECT order_id FROM dw.order_detail")
    assert res_default.limit == 1000
    assert res_default.safe_sql.endswith("LIMIT 1000")
    assert res_default.exec_sql.endswith("LIMIT 1001")

    # Small explicit limit preserved
    res_small = validate_and_rewrite_sql("SELECT order_id FROM dw.order_detail LIMIT 25")
    assert res_small.limit == 25
    assert res_small.safe_sql.endswith("LIMIT 25")
    assert res_small.exec_sql.endswith("LIMIT 26")

    # Oversized LIMIT 9999999 clamped to max_limit=10000
    res_huge = validate_and_rewrite_sql("SELECT order_id FROM dw.order_detail LIMIT 9999999")
    assert res_huge.limit == 10000
    assert res_huge.safe_sql.endswith("LIMIT 10000")
    assert res_huge.exec_sql.endswith("LIMIT 10001")
    assert "9999999" not in res_huge.safe_sql
    assert "9999999" not in res_huge.exec_sql

    # Oversized FETCH FIRST clamped to max_limit=10000
    res_fetch = validate_and_rewrite_sql(
        "SELECT order_id FROM dw.order_detail FETCH FIRST 999999 ROWS ONLY"
    )
    assert res_fetch.limit == 10000
    assert res_fetch.safe_sql.endswith("LIMIT 10000")
    assert res_fetch.exec_sql.endswith("LIMIT 10001")

    # OFFSET preserved alongside rewritten LIMIT
    res_offset = validate_and_rewrite_sql(
        "SELECT order_id FROM dw.order_detail ORDER BY purchase_ts DESC LIMIT 50 OFFSET 10"
    )
    assert res_offset.limit == 50
    assert "LIMIT 50" in res_offset.safe_sql and "OFFSET 10" in res_offset.safe_sql
    assert "LIMIT 51" in res_offset.exec_sql and "OFFSET 10" in res_offset.exec_sql

    # Inner oversized LIMIT inside CTE also clamped to max_limit
    res_inner = validate_and_rewrite_sql(
        "WITH c AS (SELECT order_id FROM dw.order_detail LIMIT 999999) SELECT * FROM c LIMIT 10"
    )
    assert res_inner.limit == 10
    assert "999999" not in res_inner.safe_sql
    assert "LIMIT 10000" in res_inner.safe_sql
    assert res_inner.exec_sql.endswith("LIMIT 11")

    # Zero limit produces LIMIT 0 / LIMIT 1
    res_zero = validate_and_rewrite_sql("SELECT order_id FROM dw.order_detail LIMIT 0")
    assert res_zero.limit == 0
    assert res_zero.safe_sql.endswith("LIMIT 0")
    assert res_zero.exec_sql.endswith("LIMIT 1")
