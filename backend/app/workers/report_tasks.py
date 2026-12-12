"""Celery chord tasks for asynchronous multi-section report generation (SSOT Section 4.3 & 9.1).

Key guarantees:
- `plan_report` dispatches `chord(run_section × N, finalize_report)` ASYNCHRONOUSLY via `.apply_async()`
  and NEVER calls `.get()` inside a Celery task.
- `run_section` explicitly sets `ignore_result=False` (for chord tracking) and catches ALL exceptions,
  NEVER raising so a single failing section degrades cleanly without aborting the chord.
- `finalize_report` runs cross-section consistency summary, marks failed sections with
  "该维度暂无足够数据", writes Markdown to `STORAGE_DIR/reports/{report_id}.md`, and emits `report_finished`.
"""

from __future__ import annotations

from typing import Any

from celery import chord
from sqlalchemy import select

from app.core.database import sync_session_scope
from app.core.logging import get_logger
from app.models import Report, ReportSection, User
from app.services.report_service import (
    FAILED_SECTION_PLACEHOLDER,
    INJECT_FAILURE_MARKER,
    build_executive_summary_and_consistency,
    plan_report_sections,
    render_report_markdown,
    safe_emit_report_event,
    write_report_markdown,
)
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


def _extract_sqls_from_analysis(result: dict[str, Any]) -> list[str]:
    sqls: list[str] = []
    seen: set[str] = set()

    def _add(sql: Any) -> None:
        if isinstance(sql, str):
            cleaned = sql.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                sqls.append(cleaned)

    for s in result.get("sqls") or []:
        _add(s)

    datasets = result.get("datasets") or {}
    if isinstance(datasets, dict):
        for meta in datasets.values():
            if isinstance(meta, dict):
                _add(meta.get("sql"))

    for ev in result.get("evidence") or []:
        if isinstance(ev, dict):
            _add(ev.get("sql"))

    return sqls


def _normalize_analysis_result(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {
            "answer": str(raw or ""),
            "datasets": {},
            "charts": [],
            "evidence": [],
            "sqls": [],
        }
    answer = (
        raw.get("answer")
        or raw.get("content")
        or raw.get("final_answer")
        or raw.get("summary")
        or ""
    )
    return {
        "answer": str(answer),
        "datasets": raw.get("datasets") if isinstance(raw.get("datasets"), dict) else {},
        "charts": raw.get("charts") if isinstance(raw.get("charts"), list) else [],
        "evidence": raw.get("evidence") if isinstance(raw.get("evidence"), list) else [],
        "sqls": _extract_sqls_from_analysis(raw),
    }


@celery_app.task(name="app.workers.report_tasks.plan_report", queue="report")
def plan_report(report_id: str) -> dict[str, Any]:
    """Plan 4-5 report sections, insert into `app.report_sections`, and asynchronously dispatch chord."""
    logger.info("plan_report_started", report_id=report_id)
    try:
        with sync_session_scope() as session:
            report = session.get(Report, report_id)
            if report is None:
                logger.warning("plan_report_not_found", report_id=report_id)
                return {"report_id": report_id, "status": "not_found"}

            if report.status in {"done", "finalizing"}:
                return {"report_id": report_id, "status": report.status, "skipped": True}

            report.status = "planning"
            topic = report.topic
            period = report.period

        safe_emit_report_event(
            report_id,
            "report_planning",
            {"report_id": report_id, "topic": topic, "period": period},
        )

        section_ids: list[int] = []
        sections_meta: list[dict[str, Any]] = []

        with sync_session_scope() as session:
            report = session.get(Report, report_id)
            if report is None:
                return {"report_id": report_id, "status": "not_found"}

            existing_sections = list(
                session.execute(
                    select(ReportSection)
                    .where(ReportSection.report_id == report_id)
                    .order_by(ReportSection.idx.asc())
                )
                .scalars()
                .all()
            )

            if existing_sections:
                sections = existing_sections
            else:
                planned = plan_report_sections(topic, period, report_id=report_id)
                sections = []
                for item in planned:
                    sec = ReportSection(
                        report_id=report_id,
                        idx=int(item["idx"]),
                        title=str(item["title"]),
                        sub_query=str(item["sub_query"]),
                        status="pending",
                    )
                    session.add(sec)
                    sections.append(sec)
                session.flush()

            for sec in sections:
                section_ids.append(sec.id)
                sections_meta.append(
                    {
                        "id": sec.id,
                        "idx": sec.idx,
                        "title": sec.title,
                        "sub_query": sec.sub_query,
                        "status": sec.status,
                    }
                )

            report.plan_json = {
                "topic": topic,
                "period": period,
                "sections": sections_meta,
            }
            report.status = "running"

        safe_emit_report_event(
            report_id,
            "report_planned",
            {"report_id": report_id, "status": "running", "sections": sections_meta},
        )

        # Asynchronous chord dispatch — strictly NO `.get()` inside Celery tasks!
        header = [run_section.s(report_id, sec_id) for sec_id in section_ids]
        callback = finalize_report.s(report_id)
        async_result = chord(header, callback).apply_async()

        logger.info(
            "plan_report_chord_dispatched",
            report_id=report_id,
            section_count=len(section_ids),
            chord_task_id=str(getattr(async_result, "id", "")),
        )
        return {
            "report_id": report_id,
            "status": "running",
            "section_ids": section_ids,
        }
    except Exception as exc:
        logger.exception("plan_report_failed", report_id=report_id, error=str(exc))
        try:
            with sync_session_scope() as session:
                report = session.get(Report, report_id)
                if report is not None:
                    report.status = "failed"
        except Exception:
            pass
        safe_emit_report_event(
            report_id,
            "report_finished",
            {"report_id": report_id, "status": "failed", "error": str(exc)[:500]},
        )
        return {"report_id": report_id, "status": "failed", "error": str(exc)[:500]}


@celery_app.task(
    name="app.workers.report_tasks.run_section",
    queue="report",
    ignore_result=False,
)
def run_section(report_id: str, section_id: int) -> dict[str, Any]:
    """Execute one report section non-interactively.

    CRITICAL: Explicitly `ignore_result=False` for chord tracking.
    MUST catch ALL exceptions and NEVER raise so partial failures degrade gracefully.
    """
    section_idx = 0
    section_title = ""
    try:
        with sync_session_scope() as session:
            section = session.get(ReportSection, section_id)
            if section is None or section.report_id != report_id:
                return {
                    "section_id": section_id,
                    "status": "failed",
                    "reason": "Report section not found",
                }
            report = session.get(Report, report_id)
            if report is None:
                return {
                    "section_id": section_id,
                    "status": "failed",
                    "reason": "Parent report not found",
                }
            owner = session.get(User, report.user_id)
            owner_role = owner.role if owner is not None else "analyst"
            owner_seller_id = owner.seller_id if owner is not None else None

            section.status = "running"
            section.error = None
            section_idx = section.idx
            section_title = section.title
            sub_query = section.sub_query
            owner_user_id = report.user_id

        safe_emit_report_event(
            report_id,
            "section_started",
            {
                "report_id": report_id,
                "section_id": section_id,
                "idx": section_idx,
                "title": section_title,
                "status": "running",
            },
        )

        # Deterministic partial-failure injection hook for testing chord isolation
        if INJECT_FAILURE_MARKER in sub_query or INJECT_FAILURE_MARKER in section_title:
            raise RuntimeError("Injected section failure (__INJECT_FAILURE__)")

        from app.agent.chat_graph import run_analysis_noninteractive

        raw_result = run_analysis_noninteractive(
            sub_query,
            user_id=owner_user_id,
            user_role=owner_role,
            seller_id=owner_seller_id,
            run_id=f"{report_id}_sec{section_idx}",
            deadline_seconds=90.0,
        )
        normalized = _normalize_analysis_result(raw_result)

        with sync_session_scope() as session:
            section = session.get(ReportSection, section_id)
            if section is not None:
                section.status = "done"
                section.result_json = normalized
                section.error = None

        safe_emit_report_event(
            report_id,
            "section_finished",
            {
                "report_id": report_id,
                "section_id": section_id,
                "idx": section_idx,
                "title": section_title,
                "status": "done",
                "charts_count": len(normalized["charts"]),
            },
        )
        return {
            "section_id": section_id,
            "idx": section_idx,
            "title": section_title,
            "status": "done",
            "result": normalized,
        }
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"[:1000]
        logger.warning(
            "run_section_failed_isolated",
            report_id=report_id,
            section_id=section_id,
            reason=reason,
        )
        try:
            with sync_session_scope() as session:
                section = session.get(ReportSection, section_id)
                if section is not None:
                    section.status = "failed"
                    section.error = reason
                    section.result_json = {
                        "placeholder": FAILED_SECTION_PLACEHOLDER,
                        "answer": FAILED_SECTION_PLACEHOLDER,
                        "error": reason,
                        "datasets": {},
                        "charts": [],
                        "evidence": [],
                        "sqls": [],
                    }
        except Exception as db_exc:
            logger.error(
                "run_section_failed_db_update_error",
                report_id=report_id,
                section_id=section_id,
                error=str(db_exc),
            )

        safe_emit_report_event(
            report_id,
            "section_failed",
            {
                "report_id": report_id,
                "section_id": section_id,
                "idx": section_idx,
                "title": section_title,
                "status": "failed",
                "reason": reason,
                "placeholder": FAILED_SECTION_PLACEHOLDER,
            },
        )
        # NEVER raise — return structured failure payload so Celery chord completes cleanly
        return {
            "section_id": section_id,
            "idx": section_idx,
            "title": section_title,
            "status": "failed",
            "reason": reason,
        }


@celery_app.task(name="app.workers.report_tasks.finalize_report", queue="report")
def finalize_report(section_results: Any, report_id: str) -> dict[str, Any]:
    """Chord callback: synthesize executive summary, handle partial failures, persist Markdown, emit `report_finished`."""
    logger.info("finalize_report_started", report_id=report_id)

    results_list: list[dict[str, Any]]
    if isinstance(section_results, list):
        results_list = [r for r in section_results if isinstance(r, dict)]
    elif isinstance(section_results, dict):
        results_list = [section_results]
    else:
        results_list = []

    result_by_id: dict[int, dict[str, Any]] = {}
    for item in results_list:
        sid = item.get("section_id")
        if sid is not None:
            result_by_id[int(sid)] = item

    try:
        with sync_session_scope() as session:
            report = session.get(Report, report_id)
            if report is None:
                logger.warning("finalize_report_not_found", report_id=report_id)
                return {"report_id": report_id, "status": "not_found"}

            report.status = "finalizing"
            topic = report.topic
            period = report.period

            db_sections = list(
                session.execute(
                    select(ReportSection)
                    .where(ReportSection.report_id == report_id)
                    .order_by(ReportSection.idx.asc())
                )
                .scalars()
                .all()
            )

            sections_data: list[dict[str, Any]] = []
            all_charts: list[dict[str, Any]] = []

            for sec in db_sections:
                cb_item = result_by_id.get(sec.id) or {}
                sec_status = sec.status
                if cb_item.get("status") == "failed":
                    sec_status = "failed"

                if sec_status != "done":
                    reason = (
                        sec.error
                        or cb_item.get("reason")
                        or "该章节未能在预期时间内完成分析"
                    )
                    sec.status = "failed"
                    sec.error = str(reason)[:1000]
                    sec.result_json = {
                        "placeholder": FAILED_SECTION_PLACEHOLDER,
                        "answer": FAILED_SECTION_PLACEHOLDER,
                        "error": sec.error,
                        "datasets": {},
                        "charts": [],
                        "evidence": [],
                        "sqls": [],
                    }
                    sections_data.append(
                        {
                            "section_id": sec.id,
                            "idx": sec.idx,
                            "title": sec.title,
                            "sub_query": sec.sub_query,
                            "status": "failed",
                            "answer": FAILED_SECTION_PLACEHOLDER,
                            "placeholder": FAILED_SECTION_PLACEHOLDER,
                            "reason": sec.error,
                            "charts": [],
                            "datasets": {},
                            "evidence": [],
                            "sqls": [],
                        }
                    )
                else:
                    res = sec.result_json or cb_item.get("result") or {}
                    raw_charts = res.get("charts")
                    charts: list[Any] = raw_charts if isinstance(raw_charts, list) else []
                    for ch in charts:
                        if isinstance(ch, dict):
                            all_charts.append(
                                {**ch, "section_idx": sec.idx, "section_title": sec.title}
                            )
                    sections_data.append(
                        {
                            "section_id": sec.id,
                            "idx": sec.idx,
                            "title": sec.title,
                            "sub_query": sec.sub_query,
                            "status": "done",
                            "answer": str(res.get("answer") or ""),
                            "charts": charts,
                            "datasets": res.get("datasets") or {},
                            "evidence": res.get("evidence") or [],
                            "sqls": res.get("sqls") or [],
                        }
                    )

        safe_emit_report_event(
            report_id,
            "report_finalizing",
            {"report_id": report_id, "status": "finalizing"},
        )

        summary_info = build_executive_summary_and_consistency(
            topic,
            period,
            sections_data,
            report_id=report_id,
        )

        with sync_session_scope() as session:
            report = session.get(Report, report_id)
            if report is None:
                return {"report_id": report_id, "status": "not_found"}

            markdown_text = render_report_markdown(report, sections_data, summary_info)
            rel_path = write_report_markdown(report_id, markdown_text)

            report.markdown_rel_path = rel_path
            report.content_json = {
                "topic": report.topic,
                "period": report.period,
                "executive_summary": summary_info["executive_summary"],
                "consistency_check": summary_info["consistency_check"],
                "recommendations": summary_info["recommendations"],
                "succeeded_count": summary_info["succeeded_count"],
                "failed_count": summary_info["failed_count"],
                "total_sections": summary_info["total_sections"],
                "sections": sections_data,
                "charts": all_charts,
                "markdown": markdown_text,
            }
            report.status = "done"

        safe_emit_report_event(
            report_id,
            "report_finished",
            {
                "report_id": report_id,
                "status": "done",
                "markdown_rel_path": rel_path,
                "succeeded_count": summary_info["succeeded_count"],
                "failed_count": summary_info["failed_count"],
                "total_sections": summary_info["total_sections"],
            },
        )
        logger.info(
            "finalize_report_done",
            report_id=report_id,
            succeeded=summary_info["succeeded_count"],
            failed=summary_info["failed_count"],
            markdown_rel_path=rel_path,
        )
        return {
            "report_id": report_id,
            "status": "done",
            "markdown_rel_path": rel_path,
            "succeeded_count": summary_info["succeeded_count"],
            "failed_count": summary_info["failed_count"],
        }
    except Exception as exc:
        logger.exception("finalize_report_failed", report_id=report_id, error=str(exc))
        try:
            with sync_session_scope() as session:
                report = session.get(Report, report_id)
                if report is not None:
                    report.status = "failed"
        except Exception:
            pass
        safe_emit_report_event(
            report_id,
            "report_finished",
            {"report_id": report_id, "status": "failed", "error": str(exc)[:500]},
        )
        return {"report_id": report_id, "status": "failed", "error": str(exc)[:500]}
