"""Seed initial users: admin, analyst_demo, and seller_demo (bound to a high-volume Olist seller)."""

from __future__ import annotations

import sys

from sqlalchemy import select, text

from app.core.database import sync_session_scope
from app.core.security import hash_password
from app.models import SimClock, User


def seed_users() -> None:
    with sync_session_scope() as session:
        # Ensure singleton sim_clock exists
        clock = session.execute(select(SimClock).where(SimClock.id == 1)).scalar_one_or_none()
        if clock is None:
            session.add(SimClock(id=1))

        # Pick a top Olist seller with rich orders & reviews for realistic RLS demonstrations
        top_seller_row = session.execute(
            text("""
                SELECT oi.seller_id, COUNT(DISTINCT oi.order_id) AS order_cnt
                FROM olist.order_items oi
                GROUP BY oi.seller_id
                ORDER BY order_cnt DESC, oi.seller_id ASC
                LIMIT 1
            """)
        ).first()
        if top_seller_row is None:
            raise RuntimeError("olist.order_items is empty; run scripts/load_olist.py first.")
        demo_seller_id = str(top_seller_row[0])
        demo_seller_orders = int(top_seller_row[1])

        defaults = [
            ("admin", "admin123456", "admin", None, 1_000_000),
            ("analyst_demo", "analyst123456", "analyst", None, 300_000),
            ("seller_demo", "seller123456", "seller", demo_seller_id, 200_000),
        ]

        for username, raw_pw, role, seller_id, quota in defaults:
            existing = session.execute(
                select(User).where(User.username == username)
            ).scalar_one_or_none()
            if existing is None:
                session.add(
                    User(
                        username=username,
                        password_hash=hash_password(raw_pw),
                        role=role,
                        seller_id=seller_id,
                        daily_token_quota=quota,
                    )
                )
                print(f"[CREATED] user={username} role={role} seller_id={seller_id}")
            else:
                if role == "seller" and existing.seller_id != seller_id:
                    existing.seller_id = seller_id
                print(f"[EXISTS ] user={username} role={existing.role} seller_id={existing.seller_id}")

        print(f"Demo seller bound to seller_id={demo_seller_id} ({demo_seller_orders:,d} orders).")


if __name__ == "__main__":
    try:
        seed_users()
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
