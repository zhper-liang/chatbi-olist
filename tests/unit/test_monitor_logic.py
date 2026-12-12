"""Unit tests for monitoring logic, SimClock cooldown isolation, RuleExtractor, Mock Webhook,
report degradation helpers, batch tagging fallback, and Celery Beat schedule.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import REPO_ROOT
from app.services.monitor_service import (
    RuleExtractor,
    assert_uses_sim_now,
    compare_metric,
    compute_next_run,
    compute_window_start,
    is_in_cooldown,
    rewrite_sql_to_sim_now,
)
from app.services.report_service import (
    FAILED_SECTION_PLACEHOLDER,
    INJECT_FAILURE_MARKER,
    build_default_report_plan,
    build_executive_summary_and_consistency,
    render_report_markdown,
)
from app.workers.batch_tasks import tag_review_fallback
from app.workers.maintenance_tasks import BEAT_SCHEDULE
from app.workers.report_tasks import run_section


def _load_mock_webhook_module() -> Any:
    script_path = Path(REPO_ROOT) / "scripts" / "mock_webhook.py"
    spec = importlib.util.spec_from_file_location("mock_webhook_test_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mock_webhook_test_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Operator evaluation (`compare_metric`)
# ---------------------------------------------------------------------------


class TestCompareMetric:
    @pytest.mark.parametrize(
        ("value", "operator", "threshold", "expected"),
        [
            (0.15, ">", 0.12, True),
            (0.12, ">", 0.12, False),
            (0.10, ">", 0.12, False),
            (0.12, ">=", 0.12, True),
            (0.121, ">=", 0.12, True),
            (0.119, ">=", 0.12, False),
            (3.4, "<", 3.5, True),
            (3.5, "<", 3.5, False),
            (3.6, "<", 3.5, False),
            (3.5, "<=", 3.5, True),
            (3.49, "<=", 3.5, True),
            (3.51, "<=", 3.5, False),
            (10.0, "==", 10.0, True),
            (0.1 + 0.2, "==", 0.3, True),
            (10.1, "==", 10.0, False),
        ],
    )
    def test_valid_operators(
        self, value: float, operator: str, threshold: float, expected: bool
    ) -> None:
        assert compare_metric(value, operator, threshold) is expected

    @pytest.mark.parametrize("bad_op", ["!=", "=", "<>", "LIKE", ""])
    def test_invalid_operator_raises(self, bad_op: str) -> None:
        with pytest.raises(ValueError, match="Unsupported operator"):
            compare_metric(1.0, bad_op, 1.0)

    def test_nan_raises(self) -> None:
        with pytest.raises(ValueError, match="NaN"):
            compare_metric(float("nan"), ">", 0.1)
        with pytest.raises(ValueError, match="NaN"):
            compare_metric(0.2, ">", float("nan"))


# ---------------------------------------------------------------------------
# 2. `sim` / `real` cooldown isolation (`is_in_cooldown`)
# ---------------------------------------------------------------------------


class TestCooldownIsolation:
    def test_none_last_alert_or_zero_cooldown(self) -> None:
        now = datetime(2018, 2, 10, 0, 0, 0)
        assert is_in_cooldown(None, now, 1440) is False
        assert is_in_cooldown(now, now, 0) is False
        assert is_in_cooldown(now, now, -10) is False

    def test_within_and_at_boundary(self) -> None:
        last_alert = datetime(2018, 2, 10, 0, 0, 0)
        # Same instant -> in cooldown
        assert is_in_cooldown(last_alert, last_alert, 1440) is True
        # 23h59m later -> still in cooldown
        assert is_in_cooldown(last_alert, last_alert + timedelta(minutes=1439), 1440) is True
        # Exactly 24h later -> cooldown expired
        assert is_in_cooldown(last_alert, last_alert + timedelta(minutes=1440), 1440) is False
        # 25h later -> cooldown expired
        assert is_in_cooldown(last_alert, last_alert + timedelta(hours=25), 1440) is False

    def test_sim_vs_real_clock_strict_isolation(self) -> None:
        """SimClock advances 1 day in 5 real seconds: sim rule clears 24h cooldown, real rule stays suppressed."""
        cooldown_minutes = 1440  # 24 hours

        # Simulation time domain: 1 simulated day passes while wall clock only advances 5 seconds
        sim_last_alert = datetime(2018, 2, 14, 0, 0, 0)
        sim_next_tick = sim_last_alert + timedelta(days=1)
        assert is_in_cooldown(sim_last_alert, sim_next_tick, cooldown_minutes) is False

        # Real time domain: only 5 wall-clock seconds pass -> MUST remain in cooldown
        real_last_alert = datetime(2026, 12, 13, 12, 0, 0)
        real_5s_later = real_last_alert + timedelta(seconds=5)
        assert is_in_cooldown(real_last_alert, real_5s_later, cooldown_minutes) is True

    def test_rewound_sim_clock_does_not_suppress_new_replay(self) -> None:
        last_alert = datetime(2018, 3, 20, 0, 0, 0)
        rewound_sim_now = datetime(2018, 1, 5, 0, 0, 0)
        assert is_in_cooldown(last_alert, rewound_sim_now, 1440) is False

    def test_mixed_timezone_awareness_handled_safely(self) -> None:
        last_aware = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
        now_naive = datetime(2026, 12, 13, 10, 30, 0)
        assert is_in_cooldown(last_aware, now_naive, 60) is True
        assert is_in_cooldown(last_aware, datetime(2026, 12, 13, 11, 0, 0), 60) is False


# ---------------------------------------------------------------------------
# 3. `croniter` next_run & window_start
# ---------------------------------------------------------------------------


class TestCronHelpers:
    def test_daily_next_run(self) -> None:
        base = datetime(2018, 2, 1, 0, 0, 0)
        nxt = compute_next_run("0 0 * * *", base)
        assert nxt == datetime(2018, 2, 2, 0, 0, 0)

    def test_hourly_next_run(self) -> None:
        base = datetime(2018, 2, 1, 14, 15, 0)
        nxt = compute_next_run("0 * * * *", base)
        assert nxt == datetime(2018, 2, 1, 15, 0, 0)

    def test_every_15_minutes_next_run(self) -> None:
        base = datetime(2018, 2, 1, 14, 15, 0)
        nxt = compute_next_run("*/15 * * * *", base)
        assert nxt == datetime(2018, 2, 1, 14, 30, 0)

    def test_window_start_idempotent_within_same_day(self) -> None:
        w1 = compute_window_start("0 0 * * *", datetime(2018, 2, 15, 0, 0, 0))
        w2 = compute_window_start("0 0 * * *", datetime(2018, 2, 15, 13, 45, 10))
        w3 = compute_window_start("0 0 * * *", datetime(2018, 2, 16, 0, 0, 0))
        assert w1 == datetime(2018, 2, 15, 0, 0, 0)
        assert w2 == w1
        assert w3 == datetime(2018, 2, 16, 0, 0, 0)

    def test_invalid_cron_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid cron"):
            compute_next_run("not a cron", datetime(2018, 2, 1, 0, 0, 0))
        with pytest.raises(ValueError, match="Invalid cron"):
            compute_window_start("99 99 * * *", datetime(2018, 2, 1, 0, 0, 0))


# ---------------------------------------------------------------------------
# 4. RuleExtractor & `dw.sim_now()` enforcement
# ---------------------------------------------------------------------------


class TestRuleExtractorAndSimNow:
    @pytest.mark.parametrize(
        "bad_sql",
        [
            "SELECT COUNT(*) FROM dw.order_detail WHERE purchase_ts >= CURRENT_DATE - INTERVAL '7 days'",
            "SELECT COUNT(*) FROM dw.order_detail WHERE purchase_ts >= NOW() - INTERVAL '7 days'",
            "SELECT COUNT(*) FROM dw.order_detail WHERE purchase_ts >= current_timestamp - INTERVAL '7 days'",
            "SELECT COUNT(*) FROM dw.order_detail WHERE purchase_ts >= LOCALTIMESTAMP - INTERVAL '7 days'",
            "SELECT COUNT(*) FROM dw.order_detail WHERE purchase_ts >= clock_timestamp() - INTERVAL '7 days'",
            # Mixing dw.sim_now() AND NOW() must still be rejected
            "SELECT COUNT(*) FROM dw.order_detail WHERE purchase_ts BETWEEN dw.sim_now() - INTERVAL '7 days' AND NOW()",
            # Missing dw.sim_now() entirely must be rejected
            "SELECT AVG(CASE WHEN is_late THEN 1.0 ELSE 0.0 END) FROM dw.order_detail WHERE order_status = 'delivered'",
        ],
    )
    def test_assert_uses_sim_now_rejects_wall_clock_and_unanchored(self, bad_sql: str) -> None:
        with pytest.raises(ValueError):
            assert_uses_sim_now(bad_sql)
        with pytest.raises(ValueError):
            RuleExtractor.validate_rule_sql(bad_sql)

    def test_rewrite_sql_to_sim_now_replaces_wall_clock_functions(self) -> None:
        raw = (
            "SELECT AVG(CASE WHEN is_late THEN 1.0 ELSE 0.0 END) AS metric_value "
            "FROM dw.order_detail "
            "WHERE order_status = 'delivered' "
            "AND purchase_ts > CURRENT_DATE - INTERVAL '7 days' "
            "AND purchase_ts <= NOW()"
        )
        rewritten = rewrite_sql_to_sim_now(raw)
        assert "CURRENT_DATE" not in rewritten.upper()
        assert "NOW()" not in rewritten.upper().replace("SIM_NOW()", "")
        assert rewritten.lower().count("dw.sim_now()") == 2
        # Must pass strict validator afterwards
        validated = RuleExtractor.validate_rule_sql(rewritten)
        assert "dw.sim_now()" in validated.lower()

    def test_extract_late_delivery_rule_deterministic(self) -> None:
        extractor = RuleExtractor()
        res = extractor.extract("7日物流延期率超过12%时告警", use_llm=False)

        assert res["metric"] == "late_delivery_rate"
        assert res["operator"] == ">"
        assert res["threshold"] == pytest.approx(0.12)
        assert res["window_days"] == 7
        assert res["cron"] == "0 0 * * *"
        assert "dw.sim_now()" in res["sql"].lower()
        assert "CURRENT_DATE" not in res["sql"].upper()
        assert "dw.order_detail" in res["sql"].lower()
        assert res["dsl_json"]["metrics"] == ["late_delivery_rate"]
        assert res["dsl_json"]["window_days"] == 7

    def test_extract_state_filtered_bad_review_hourly(self) -> None:
        extractor = RuleExtractor()
        res = extractor.extract("近14天圣保罗州差评率高于15%每小时检查", use_llm=False)

        assert res["metric"] == "bad_review_rate"
        assert res["operator"] == ">"
        assert res["threshold"] == pytest.approx(0.15)
        assert res["window_days"] == 14
        assert res["cron"] == "0 * * * *"
        assert "customer_state = 'SP'" in res["sql"]
        assert "dw.sim_now()" in res["sql"].lower()
        assert res["dsl_json"]["filters"] == [
            {"field": "customer_state", "op": "=", "value": "SP"}
        ]

    def test_extract_gmv_wan_and_weekly_score(self) -> None:
        extractor = RuleExtractor()
        gmv_res = extractor.extract("30日GMV低于10万时告警", use_llm=False)
        assert gmv_res["metric"] == "gmv"
        assert gmv_res["operator"] == "<"
        assert gmv_res["threshold"] == pytest.approx(100_000.0)
        assert gmv_res["window_days"] == 30
        assert "dw.order_item_detail" in gmv_res["sql"].lower()
        assert "dw.sim_now()" in gmv_res["sql"].lower()

        score_res = extractor.extract("近7天平均评分小于等于3.5每周检查", use_llm=False)
        assert score_res["metric"] == "avg_review_score"
        assert score_res["operator"] == "<="
        assert score_res["threshold"] == pytest.approx(3.5)
        assert score_res["cron"] == "0 0 * * 1"

    def test_extract_llm_output_rewrites_accidental_current_date(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Even if an LLM emits CURRENT_DATE/NOW(), RuleExtractor enforces dw.sim_now()."""

        class _StubModel:
            def invoke(self, _messages: Any) -> Any:
                return SimpleNamespace(
                    content=json.dumps(
                        {
                            "name": "7日延期率告警",
                            "metric": "late_delivery_rate",
                            "operator": ">",
                            "threshold": 0.12,
                            "cron": "0 0 * * *",
                            "window_days": 7,
                            "sql": (
                                "SELECT AVG(CASE WHEN is_late THEN 1.0 ELSE 0.0 END) AS metric_value "
                                "FROM dw.order_detail "
                                "WHERE order_status = 'delivered' "
                                "AND purchase_ts >= CURRENT_DATE - INTERVAL '7 days' "
                                "AND purchase_ts <= NOW()"
                            ),
                            "dsl_json": {"metrics": ["late_delivery_rate"], "window_days": 7},
                        }
                    )
                )

        monkeypatch.setattr(
            "app.services.monitor_service.get_chat_model",
            lambda *_args, **_kwargs: _StubModel(),
        )
        extractor = RuleExtractor()
        res = extractor.extract("7日物流延期率超过12%时告警", use_llm=True)
        assert "CURRENT_DATE" not in res["sql"].upper()
        assert "dw.sim_now()" in res["sql"].lower()
        assert res["threshold"] == pytest.approx(0.12)


# ---------------------------------------------------------------------------
# 5. Mock Webhook receiver (`scripts/mock_webhook.py`)
# ---------------------------------------------------------------------------


class TestMockWebhookReceiver:
    def test_webhook_endpoints_lifecycle(self) -> None:
        mod = _load_mock_webhook_module()
        client = TestClient(mod.app)

        # Clean slate
        resp = client.delete("/events")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

        # Healthz
        h = client.get("/healthz")
        assert h.status_code == 200
        assert h.json() == {"status": "ok", "events_count": 0}

        # POST /webhook
        card = {
            "event": "monitor_alert",
            "rule_id": 42,
            "rule_name": "7日物流延期率>12.0%告警",
            "metric_value": 0.165,
            "threshold": 0.12,
            "diagnosis_summary": "RJ州物流承运商延期率激增。",
        }
        p1 = client.post(
            "/webhook",
            json=card,
            headers={"Authorization": "Bearer super-secret-token", "X-Alert-Source": "chatbi"},
        )
        assert p1.status_code == 200
        body1 = p1.json()
        assert body1["ok"] is True
        assert body1["count"] == 1
        assert body1["id"].startswith("wh_")

        # GET /events
        ev = client.get("/events")
        assert ev.status_code == 200
        ev_data = ev.json()
        assert ev_data["total"] == 1
        recorded = ev_data["items"][0]
        assert recorded["payload"] == card
        assert "authorization" not in {k.lower() for k in recorded["headers"]}
        assert recorded["headers"].get("x-alert-source") == "chatbi"

        # Healthz reflects event count
        assert client.get("/healthz").json()["events_count"] == 1

        # DELETE /events clears store
        d = client.delete("/events")
        assert d.status_code == 200
        assert d.json() == {"ok": True, "cleared": 1}
        assert client.get("/events").json() == {"items": [], "total": 0}


# ---------------------------------------------------------------------------
# 6. Report Chord Contracts, Batch Tagging Fallback & Beat Schedule
# ---------------------------------------------------------------------------


class TestReportBatchAndBeatContracts:
    def test_run_section_explicitly_sets_ignore_result_false(self) -> None:
        assert run_section.ignore_result is False

    def test_report_markdown_degrades_failed_section_cleanly(self) -> None:
        plan = build_default_report_plan(f"2018 Q2 经营复盘 {INJECT_FAILURE_MARKER}", "2018-Q2")
        assert len(plan) == 4
        assert any(INJECT_FAILURE_MARKER in s["sub_query"] for s in plan)

        fake_report = SimpleNamespace(
            id="rpt_test1234",
            topic="2018 Q2 经营与履约复盘",
            period="2018-Q2",
        )
        sections_data = [
            {
                "idx": 1,
                "title": "整体经营概览",
                "status": "done",
                "answer": "2018 Q2 平台 GMV 稳健增长，订单量突破 2 万单。",
                "sqls": ["SELECT SUM(price) FROM dw.order_item_detail"],
            },
            {
                "idx": 2,
                "title": "物流履约质量",
                "status": "failed",
                "reason": "Injected failure",
                "answer": FAILED_SECTION_PLACEHOLDER,
            },
        ]
        summary = build_executive_summary_and_consistency(
            fake_report.topic, fake_report.period, sections_data
        )
        assert summary["succeeded_count"] == 1
        assert summary["failed_count"] == 1

        md = render_report_markdown(fake_report, sections_data, summary)  # type: ignore[arg-type]
        assert "# 2018 Q2 经营与履约复盘" in md
        assert FAILED_SECTION_PLACEHOLDER in md
        assert "整体经营概览" in md
        assert "跨章节口径一致性校验" in md

    def test_batch_review_fallback_portuguese_keywords(self) -> None:
        delayed = tag_review_fallback("Atraso", "Produto atrasou muito nos correios, nao recebi.", 1)
        assert "物流延迟" in delayed["topics"]
        assert delayed["sentiment"] == "negative"
        assert "1星差评" in delayed["comment_zh"]

        praise = tag_review_fallback("Excelente", "Ótimo produto, chegou antes do prazo! Recomendo.", 5)
        assert "好评满意" in praise["topics"]
        assert praise["sentiment"] == "positive"

    def test_beat_schedule_contains_all_required_jobs(self) -> None:
        assert "advance-sim-clock" in BEAT_SCHEDULE
        assert "scan-due-real-rules" in BEAT_SCHEDULE
        assert "cleanup-expired-datasets" in BEAT_SCHEDULE
        assert BEAT_SCHEDULE["scan-due-real-rules"]["args"] == ("real",)
