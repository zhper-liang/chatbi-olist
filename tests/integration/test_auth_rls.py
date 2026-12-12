"""Phase 1 Exit Gate integration tests: Auth, RBAC, Conversations, agent_ro security & 4-view native RLS."""

from __future__ import annotations

import uuid

import httpx
import psycopg
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.core.config import get_settings
from app.core.database import agent_ro_connection, dispose_async_engine, get_sync_engine
from app.main import app


@pytest_asyncio.fixture
async def client():
    await dispose_async_engine()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac
    await dispose_async_engine()


async def _register_user(client: httpx.AsyncClient, prefix: str = "u") -> dict:
    username = f"{prefix}_{uuid.uuid4().hex[:10]}"
    resp = await client.post(
        "/api/auth/register",
        json={
            "username": username,
            "password": "Password123!",
            # Attempt privilege escalation: must be ignored and locked to analyst
            "role": "admin",
            "seller_id": "forged_seller",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_health_ready_and_metrics(client: httpx.AsyncClient) -> None:
    r_health = await client.get("/healthz")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"

    r_ready = await client.get("/readyz")
    assert r_ready.status_code == 200
    assert r_ready.json()["status"] == "ready"
    assert r_ready.json()["checks"] == {"postgres": "ok", "redis": "ok"}

    r_metrics = await client.get("/metrics")
    assert r_metrics.status_code == 200
    assert "http_requests_total" in r_metrics.text or "process_" in r_metrics.text


@pytest.mark.asyncio
async def test_auth_register_lock_refresh_rotation_and_rbac(client: httpx.AsyncClient) -> None:
    data = await _register_user(client, "analyst")
    assert data["user"]["role"] == "analyst"
    assert data["user"]["seller_id"] is None
    access = data["access_token"]
    refresh = data["refresh_token"]

    # /api/me works
    me = await client.get("/api/me", headers={"Authorization": f"Bearer {access}"})
    assert me.status_code == 200
    assert me.json()["username"] == data["user"]["username"]

    # Analyst cannot access admin endpoints
    r_forbidden = await client.get(
        "/api/admin/audit-logs", headers={"Authorization": f"Bearer {access}"}
    )
    assert r_forbidden.status_code == 403

    # Refresh rotates token and revokes old refresh token
    r_ref = await client.post("/api/auth/refresh", json={"refresh_token": refresh})
    assert r_ref.status_code == 200
    new_refresh = r_ref.json()["refresh_token"]
    assert new_refresh != refresh

    # Reusing rotated old refresh token fails with 401
    r_reuse = await client.post("/api/auth/refresh", json={"refresh_token": refresh})
    assert r_reuse.status_code == 401

    # Logout revokes current refresh token
    r_logout = await client.post("/api/auth/logout", json={"refresh_token": new_refresh})
    assert r_logout.status_code == 204

    r_after_logout = await client.post("/api/auth/refresh", json={"refresh_token": new_refresh})
    assert r_after_logout.status_code == 401

    # Seeded admin can log in and access admin endpoints
    r_admin = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123456"}
    )
    assert r_admin.status_code == 200
    admin_tok = r_admin.json()["access_token"]
    assert r_admin.json()["user"]["role"] == "admin"

    r_clock = await client.get(
        "/api/admin/sim-clock", headers={"Authorization": f"Bearer {admin_tok}"}
    )
    assert r_clock.status_code == 200
    assert r_clock.json()["sim_now"].startswith("2018-08-31")


@pytest.mark.asyncio
async def test_conversation_crud_and_owner_isolation(client: httpx.AsyncClient) -> None:
    user_a = await _register_user(client, "owner_a")
    user_b = await _register_user(client, "other_b")
    h_a = {"Authorization": f"Bearer {user_a['access_token']}"}
    h_b = {"Authorization": f"Bearer {user_b['access_token']}"}

    # Create
    r_create = await client.post("/api/conversations", json={"title": "Q2 经营复盘"}, headers=h_a)
    assert r_create.status_code == 201
    conv_id = r_create.json()["id"]

    # List & Get
    r_list = await client.get("/api/conversations", headers=h_a)
    assert r_list.status_code == 200
    assert r_list.json()["total"] == 1

    r_get = await client.get(f"/api/conversations/{conv_id}", headers=h_a)
    assert r_get.status_code == 200
    assert r_get.json()["title"] == "Q2 经营复盘"

    # Patch title
    r_patch = await client.patch(
        f"/api/conversations/{conv_id}", json={"title": "Q2 深度分析"}, headers=h_a
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["title"] == "Q2 深度分析"

    # User B cannot access, patch, list messages, or delete User A's conversation
    assert (await client.get(f"/api/conversations/{conv_id}", headers=h_b)).status_code == 403
    assert (
        await client.patch(f"/api/conversations/{conv_id}", json={"title": "hack"}, headers=h_b)
    ).status_code == 403
    assert (
        await client.get(f"/api/conversations/{conv_id}/messages", headers=h_b)
    ).status_code == 403
    assert (await client.delete(f"/api/conversations/{conv_id}", headers=h_b)).status_code == 403

    # Owner deletes
    assert (await client.delete(f"/api/conversations/{conv_id}", headers=h_a)).status_code == 204
    assert (await client.get(f"/api/conversations/{conv_id}", headers=h_a)).status_code == 404


def test_agent_ro_cannot_write_or_read_app_schema() -> None:
    # 1. DROP / DELETE / INSERT must be rejected (read-only role + no DDL privilege)
    with pytest.raises((ProgrammingError, Exception)), agent_ro_connection(None) as conn:
        conn.execute(text("DROP TABLE olist.orders"))

    with pytest.raises((ProgrammingError, Exception)), agent_ro_connection(None) as conn:
        conn.execute(text("DELETE FROM olist.orders WHERE order_id = 'nonexistent'"))

    # 2. Direct access to app schema must be denied
    with pytest.raises((ProgrammingError, Exception)), agent_ro_connection(None) as conn:
        conn.execute(text("SELECT * FROM app.users LIMIT 1"))

    with pytest.raises((ProgrammingError, Exception)), agent_ro_connection(None) as conn:
        conn.execute(text("SELECT * FROM app.sim_clock"))

    # 3. SECURITY DEFINER dw.sim_now() STILL works for agent_ro
    with agent_ro_connection(None) as conn:
        sim_now = conn.execute(text("SELECT dw.sim_now()")).scalar_one()
        assert str(sim_now).startswith("2018-08-31")


def test_full_native_rls_isolation_across_all_four_dw_views() -> None:
    # Look up the seeded demo seller_id and compute exact ground truth as `app` owner
    sync_engine = get_sync_engine()
    with sync_engine.connect() as app_conn:
        seller_id = app_conn.execute(
            text("SELECT seller_id FROM app.users WHERE username = 'seller_demo'")
        ).scalar_one()
        assert seller_id is not None

        # Ground truth for this seller under current sim_now
        gt_items, gt_gmv, gt_item_orders = app_conn.execute(
            text("""
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN o.order_status NOT IN ('canceled','unavailable') THEN oi.price ELSE 0 END), 0),
                    COUNT(DISTINCT CASE WHEN o.order_status NOT IN ('canceled','unavailable') THEN oi.order_id END)
                FROM olist.order_items oi
                JOIN olist.orders o ON o.order_id = oi.order_id
                WHERE oi.seller_id = :sid
                  AND o.order_purchase_timestamp <= dw.sim_now()
            """),
            {"sid": seller_id},
        ).one()

        gt_orders = app_conn.execute(
            text("""
                SELECT COUNT(*)
                FROM olist.orders o
                WHERE o.order_purchase_timestamp <= dw.sim_now()
                  AND EXISTS (
                      SELECT 1 FROM olist.order_items oi
                      WHERE oi.order_id = o.order_id AND oi.seller_id = :sid
                  )
            """),
            {"sid": seller_id},
        ).scalar_one()

        gt_reviews = app_conn.execute(
            text("""
                SELECT COUNT(*)
                FROM olist.order_reviews r
                JOIN olist.orders o ON o.order_id = r.order_id
                WHERE o.order_purchase_timestamp <= dw.sim_now()
                  AND EXISTS (
                      SELECT 1 FROM olist.order_items oi
                      WHERE oi.order_id = r.order_id AND oi.seller_id = :sid
                  )
            """),
            {"sid": seller_id},
        ).scalar_one()

        gt_total_sellers = app_conn.execute(text("SELECT COUNT(*) FROM olist.sellers")).scalar_one()

    # Query ALL 4 views as admin (seller_id=None) via agent_ro
    with agent_ro_connection(None) as admin_conn:
        all_items = admin_conn.execute(text("SELECT COUNT(*) FROM dw.order_item_detail")).scalar_one()
        all_orders = admin_conn.execute(text("SELECT COUNT(*) FROM dw.order_detail")).scalar_one()
        all_reviews = admin_conn.execute(text("SELECT COUNT(*) FROM dw.review_detail")).scalar_one()
        all_sellers = admin_conn.execute(text("SELECT COUNT(*) FROM dw.seller_detail")).scalar_one()

    assert all_sellers == gt_total_sellers and all_sellers > 3000
    assert all_orders > 90_000
    assert all_items > 100_000
    assert all_reviews > 90_000

    # Query ALL 4 views as seller (seller_id=seller_demo's seller_id) via agent_ro
    with agent_ro_connection(seller_id) as seller_conn:
        # View 1: dw.order_item_detail (including avg_order_value consistency!)
        s_items, distinct_sellers, s_gmv, s_item_orders, s_aov = seller_conn.execute(
            text("""
                SELECT
                    COUNT(*),
                    COUNT(DISTINCT seller_id),
                    SUM(CASE WHEN order_status NOT IN ('canceled','unavailable') THEN price ELSE 0 END),
                    COUNT(DISTINCT CASE WHEN order_status NOT IN ('canceled','unavailable') THEN order_id END),
                    SUM(CASE WHEN order_status NOT IN ('canceled','unavailable') THEN price ELSE 0 END)
                        / NULLIF(COUNT(DISTINCT CASE WHEN order_status NOT IN ('canceled','unavailable') THEN order_id END), 0)
                FROM dw.order_item_detail
            """)
        ).one()
        assert s_items == gt_items
        assert 0 < s_items < all_items
        assert distinct_sellers == 1
        assert float(s_gmv) == pytest.approx(float(gt_gmv), rel=1e-6)
        assert s_item_orders == gt_item_orders
        assert float(s_aov) == pytest.approx(float(gt_gmv) / float(gt_item_orders), rel=1e-6)

        # View 2: dw.order_detail
        s_orders = seller_conn.execute(text("SELECT COUNT(*) FROM dw.order_detail")).scalar_one()
        assert s_orders == gt_orders
        assert 0 < s_orders < all_orders

        # View 3: dw.review_detail
        s_reviews, rev_distinct_sellers = seller_conn.execute(
            text("SELECT COUNT(*), COUNT(DISTINCT seller_id) FROM dw.review_detail")
        ).one()
        assert s_reviews == gt_reviews
        assert 0 < s_reviews < all_reviews
        assert rev_distinct_sellers == 1

        # View 4: dw.seller_detail
        s_seller_rows = seller_conn.execute(
            text("SELECT seller_id FROM dw.seller_detail")
        ).scalars().all()
        assert s_seller_rows == [seller_id]


def test_sim_clock_replay_filters_dw_views() -> None:
    settings = get_settings()
    with psycopg.connect(settings.psycopg_dsn) as app_conn:
        try:
            with app_conn.cursor() as cur:
                cur.execute("UPDATE app.sim_clock SET sim_now = TIMESTAMP '2017-06-30 23:59:59' WHERE id = 1")
            app_conn.commit()

            with agent_ro_connection(None) as ro_conn:
                cnt, max_ts = ro_conn.execute(
                    text("SELECT COUNT(*), MAX(purchase_ts) FROM dw.order_detail")
                ).one()
                assert 0 < cnt < 25_000
                assert str(max_ts) <= "2017-06-30 23:59:59"
        finally:
            with app_conn.cursor() as cur:
                cur.execute("UPDATE app.sim_clock SET sim_now = TIMESTAMP '2018-08-31 23:59:59' WHERE id = 1")
            app_conn.commit()
