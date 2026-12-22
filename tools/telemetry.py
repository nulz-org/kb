"""Zero-dependency local usage telemetry, feedback loop, and optional OTLP/HTTP JSON exporter.

Records tool and CLI invocations to local JSONL (`logs/usage.jsonl`) and explicit
quality feedback to `logs/feedback.jsonl` using OpenTelemetry GenAI Semantic
Conventions (`gen_ai.*`) plus KB-specific quality signals (`kb.*`). Optionally
exports standard OTLP/HTTP JSON traces, cumulative metrics, and feedback logs
when `OTEL_EXPORTER_OTLP_ENDPOINT` (or per-signal OTLP endpoints) is configured.

Requires Python 3.11+ standard library only. Never raises on I/O or network
errors so telemetry cannot break or stall normal KB operations.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from _telemetry_otlp import (
    DEFAULT_OTLP_TIMEOUT_S,
    DEFAULT_SERVICE_NAME,
    SCOPE_NAME,
    SERVICE_VERSION,
    _cumulative_counter_metric,
    _dispatch_otlp,
    _gauge_metric,
    build_otlp_log_payload,
    build_otlp_metrics_payload,
    build_otlp_payload,
    export_otlp_span,
    get_session_id,
    parse_kv_env,
    parse_traceparent,
    resolve_otlp_headers,
    resolve_otlp_logs_endpoint,
    resolve_otlp_metrics_endpoint,
    resolve_otlp_timeout,
    resolve_otlp_traces_endpoint,
    resolve_service_name,
)
from _telemetry_report import format_stats_report
from _telemetry_stats import (
    ACTIONABLE_FEEDBACK_VERDICTS,
    DEFAULT_LOW_SCORE_THRESHOLD,
    SEARCH_TOOLS,
    _load_jsonl_records,
    _parse_iso_utc,
    analyze_usage,
)

__all__ = [
    "ACTIONABLE_FEEDBACK_VERDICTS",
    "CLI_TO_CANONICAL_TOOL",
    "DEFAULT_LOW_SCORE_THRESHOLD",
    "DEFAULT_OTLP_TIMEOUT_S",
    "DEFAULT_SERVICE_NAME",
    "SCOPE_NAME",
    "SERVICE_VERSION",
    "TELEMETRY_SCHEMA_VERSION",
    "VALID_FEEDBACK_VERDICTS",
    "VALID_FEEDBACK_VERDICT_SET",
    "analyze_usage",
    "build_otlp_log_payload",
    "build_otlp_metrics_payload",
    "build_otlp_payload",
    "export_otlp_span",
    "format_stats_report",
    "get_session_id",
    "is_enabled",
    "load_events",
    "load_feedback",
    "parse_kv_env",
    "parse_traceparent",
    "record_event",
    "record_feedback",
    "resolve_feedback",
    "resolve_feedback_path",
    "resolve_log_path",
    "resolve_otlp_headers",
    "resolve_otlp_logs_endpoint",
    "resolve_otlp_metrics_endpoint",
    "resolve_otlp_timeout",
    "resolve_otlp_traces_endpoint",
    "resolve_service_name",
]

TELEMETRY_SCHEMA_VERSION = 1

VALID_FEEDBACK_VERDICTS = ("helpful", "partial", "missing", "inaccurate")
VALID_FEEDBACK_VERDICT_SET = frozenset(VALID_FEEDBACK_VERDICTS)

_WRITE_LOCK = threading.Lock()

CLI_TO_CANONICAL_TOOL: dict[str, str] = {
    "bootstrap": "engine_calibration_kb_bootstrap",
    "search": "engine_calibration_kb_search_topics",
    "show": "engine_calibration_kb_get_topic",
    "diagnose": "engine_calibration_kb_diagnose_symptom",
    "impact": "engine_calibration_kb_trace_impact",
    "path": "engine_calibration_kb_find_causal_path",
    "list": "engine_calibration_kb_list_domains",
    "refs_search": "engine_calibration_kb_search_manuals",
    "calc": "engine_calibration_kb_calculate",
    "feedback": "engine_calibration_kb_log_feedback",
}


def is_enabled() -> bool:
    raw = os.environ.get("ENGINE_KB_TELEMETRY", "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def resolve_log_path(root: Path) -> Path:
    override = os.environ.get("ENGINE_KB_TELEMETRY_PATH", "").strip()
    if override:
        p = Path(override)
        return p if p.is_absolute() else (root / p)
    return root / "logs" / "usage.jsonl"


def resolve_feedback_path(root: Path) -> Path:
    override = os.environ.get("ENGINE_KB_FEEDBACK_PATH", "").strip()
    if override:
        p = Path(override)
        return p if p.is_absolute() else (root / p)
    return root / "logs" / "feedback.jsonl"


def _clean_text(val: object, max_len: int = 240) -> str | None:
    if val is None:
        return None
    s = " ".join(str(val).split())
    if not s:
        return None
    return s[:max_len]


def _append_jsonl_fail_silent(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=True) + "\n"
        with _WRITE_LOCK, path.open("a", encoding="utf-8") as f:
            f.write(line)
    except (OSError, TypeError, ValueError):
        return


def _build_event_otlp_posts(
    event: dict[str, Any],
    *,
    start_ns: int,
    end_ns: int,
    parent_span_id: str | None,
) -> list[tuple[str, dict[str, Any], dict[str, str]]]:
    posts: list[tuple[str, dict[str, Any], dict[str, str]]] = []
    traces_ep = resolve_otlp_traces_endpoint()
    if traces_ep is not None:
        trace_payload = build_otlp_payload(
            event,
            start_ns=start_ns,
            end_ns=end_ns,
            parent_span_id=parent_span_id,
        )
        posts.append(
            (traces_ep, trace_payload, resolve_otlp_headers("OTEL_EXPORTER_OTLP_TRACES_HEADERS"))
        )

    metrics_ep = resolve_otlp_metrics_endpoint()
    if metrics_ep is not None:
        tool_name = str(event["gen_ai.tool.name"])
        channel = str(event["kb.channel"])
        status_str = str(event["status"])
        duration_ms = float(event["duration_ms"])
        metric_items: list[dict[str, Any]] = [
            _cumulative_counter_metric(
                "kb_tool_calls",
                labels={"tool": tool_name, "channel": channel, "status": status_str},
                ts_ns=end_ns,
            ),
            _gauge_metric(
                "kb_tool_duration",
                value=duration_ms,
                labels={"tool": tool_name, "channel": channel},
                ts_ns=end_ns,
                unit="ms",
            ),
        ]
        if status_str != "error" and tool_name in SEARCH_TOOLS and event.get("kb.hit_count") == 0:
            metric_items.append(
                _cumulative_counter_metric(
                    "kb_search_zero_hits",
                    labels={"tool": tool_name, "channel": channel},
                    ts_ns=end_ns,
                )
            )
        metrics_payload = build_otlp_metrics_payload(
            service_name=str(event["service.name"]),
            session_id=str(event["session_id"]),
            ts_ns=end_ns,
            metrics=metric_items,
        )
        posts.append(
            (
                metrics_ep,
                metrics_payload,
                resolve_otlp_headers("OTEL_EXPORTER_OTLP_METRICS_HEADERS"),
            )
        )
    return posts


def record_event(  # noqa: PLR0913
    root: Path,
    *,
    tool_name: str,
    channel: str,
    start_ns: int,
    end_ns: int | None = None,
    operation: str = "execute_tool",
    is_error: bool = False,
    error_type: str | None = None,
    error_message: str | None = None,
    attributes: dict[str, Any] | None = None,
    background_otlp: bool = False,
) -> dict[str, Any] | None:
    """Append one telemetry event to local JSONL and optionally export OTLP traces & metrics."""
    if not is_enabled():
        return None

    eff_end_ns = max(end_ns if end_ns is not None else time.time_ns(), start_ns)
    duration_ms = round((eff_end_ns - start_ns) / 1_000_000.0, 2)

    parent_trace_id, parent_span_id = parse_traceparent(os.environ.get("TRACEPARENT"))
    trace_id = parent_trace_id or secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    session_id = get_session_id()
    service_name = resolve_service_name()
    ts = dt.datetime.fromtimestamp(eff_end_ns / 1_000_000_000.0, tz=dt.UTC).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )

    event: dict[str, Any] = {
        "schema_version": TELEMETRY_SCHEMA_VERSION,
        "ts": ts,
        "trace_id": trace_id,
        "span_id": span_id,
        "session_id": session_id,
        "service.name": service_name,
        "gen_ai.operation.name": operation,
        "gen_ai.tool.name": tool_name,
        "duration_ms": duration_ms,
        "status": "error" if is_error else "ok",
        "kb.channel": channel,
    }
    if parent_span_id is not None:
        event["parent_span_id"] = parent_span_id
    if is_error:
        event["error.type"] = error_type or "ToolError"
        cleaned_msg = _clean_text(error_message, max_len=240)
        if cleaned_msg is not None:
            event["error.message"] = cleaned_msg

    if attributes is not None:
        for key, val in attributes.items():
            if val is None:
                continue
            if isinstance(val, str):
                cleaned = _clean_text(val, max_len=240)
                if cleaned is not None:
                    event[key] = cleaned
            else:
                event[key] = val

    _append_jsonl_fail_silent(resolve_log_path(root), event)
    posts = _build_event_otlp_posts(
        event,
        start_ns=start_ns,
        end_ns=eff_end_ns,
        parent_span_id=parent_span_id,
    )
    _dispatch_otlp(posts, background=background_otlp)
    return event


def _build_feedback_otlp_posts(
    entry: dict[str, Any],
    *,
    service_name: str,
    now_ns: int,
) -> list[tuple[str, dict[str, Any], dict[str, str]]]:
    posts: list[tuple[str, dict[str, Any], dict[str, str]]] = []
    norm_verdict = str(entry["verdict"])
    channel = str(entry["channel"])
    session_id = str(entry["session_id"])
    cleaned_topic = entry.get("topic_id")
    cleaned_query = entry.get("query")
    cleaned_note = str(entry["note"])

    metrics_ep = resolve_otlp_metrics_endpoint()
    if metrics_ep is not None:
        m_payload = build_otlp_metrics_payload(
            service_name=service_name,
            session_id=session_id,
            ts_ns=now_ns,
            metrics=[
                _cumulative_counter_metric(
                    "kb_feedback",
                    labels={"verdict": norm_verdict, "channel": channel},
                    ts_ns=now_ns,
                )
            ],
        )
        posts.append(
            (metrics_ep, m_payload, resolve_otlp_headers("OTEL_EXPORTER_OTLP_METRICS_HEADERS"))
        )

    logs_ep = resolve_otlp_logs_endpoint()
    if logs_ep is not None:
        body = f"kb_feedback verdict={norm_verdict}"
        if cleaned_topic is not None:
            body += f" topic={cleaned_topic}"
        body += f" note={cleaned_note}"
        l_payload = build_otlp_log_payload(
            service_name=service_name,
            session_id=session_id,
            ts_ns=now_ns,
            body=body,
            attributes={
                "kb.feedback_id": entry["id"],
                "kb.feedback_verdict": norm_verdict,
                "kb.topic_id": cleaned_topic,
                "kb.query": cleaned_query,
                "kb.channel": channel,
                "session.id": session_id,
            },
            is_error=(norm_verdict == "inaccurate"),
        )
        posts.append((logs_ep, l_payload, resolve_otlp_headers("OTEL_EXPORTER_OTLP_LOGS_HEADERS")))
    return posts


def record_feedback(  # noqa: PLR0913
    root: Path,
    *,
    verdict: str,
    note: str,
    topic_id: str | None = None,
    query: str | None = None,
    channel: str = "cli",
    background_otlp: bool = False,
) -> dict[str, Any]:
    """Record explicit KB quality feedback (helpful | partial | missing | inaccurate)."""
    norm_verdict = verdict.strip().lower()
    if norm_verdict not in VALID_FEEDBACK_VERDICT_SET:
        raise ValueError(
            f"Invalid verdict '{verdict}'. Valid: {', '.join(VALID_FEEDBACK_VERDICTS)}"
        )
    cleaned_note = _clean_text(note, max_len=500)
    if cleaned_note is None:
        raise ValueError("Feedback note must be non-empty")

    now_ns = time.time_ns()
    ts = dt.datetime.fromtimestamp(now_ns / 1_000_000_000.0, tz=dt.UTC).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    fb_id = f"fb_{secrets.token_hex(4)}"
    session_id = get_session_id()
    service_name = resolve_service_name()

    entry: dict[str, Any] = {
        "schema_version": TELEMETRY_SCHEMA_VERSION,
        "op": "add",
        "id": fb_id,
        "ts": ts,
        "session_id": session_id,
        "channel": channel,
        "verdict": norm_verdict,
        "status": "resolved" if norm_verdict == "helpful" else "open",
        "note": cleaned_note,
    }
    cleaned_topic = _clean_text(topic_id, max_len=120)
    if cleaned_topic is not None:
        entry["topic_id"] = cleaned_topic
    cleaned_query = _clean_text(query, max_len=240)
    if cleaned_query is not None:
        entry["query"] = cleaned_query

    fb_path = resolve_feedback_path(root)
    fb_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=True) + "\n"
    with _WRITE_LOCK, fb_path.open("a", encoding="utf-8") as f:
        f.write(line)

    if is_enabled():
        posts = _build_feedback_otlp_posts(entry, service_name=service_name, now_ns=now_ns)
        _dispatch_otlp(posts, background=background_otlp)

    return entry


def _fold_feedback_journal(path: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    records: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    with path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            fid = str(obj.get("id") or "").strip()
            if not fid:
                continue
            if str(obj.get("op") or "add") == "resolve":
                if fid in records:
                    records[fid]["status"] = "resolved"
                    records[fid]["resolved_at"] = obj.get("ts")
                    if obj.get("resolution"):
                        records[fid]["resolution"] = obj["resolution"]
            else:
                records[fid] = dict(obj)
                if fid not in order:
                    order.append(fid)
    return records, order


def load_feedback(
    root: Path,
    *,
    status: str = "all",
    days: int | None = None,
    now: dt.datetime | None = None,
    feedback_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Fold append-only feedback journal into current records."""
    path = feedback_path or resolve_feedback_path(root)
    if not path.exists():
        return []

    cutoff: dt.datetime | None = None
    if days is not None:
        ref_now = now or dt.datetime.now(tz=dt.UTC)
        cutoff = ref_now - dt.timedelta(days=days)

    records, order = _fold_feedback_journal(path)
    out: list[dict[str, Any]] = []
    for fid in order:
        rec = records[fid]
        if cutoff is not None:
            ts_dt = _parse_iso_utc(str(rec.get("ts", "")))
            if ts_dt is None or ts_dt < cutoff:
                continue
        if status != "all" and rec.get("status") != status:
            continue
        out.append(rec)
    return out


def resolve_feedback(
    root: Path,
    feedback_id: str,
    *,
    resolution: str | None = None,
    feedback_path: Path | None = None,
) -> dict[str, Any]:
    """Mark an existing feedback record as resolved (append-only)."""
    existing = {r["id"]: r for r in load_feedback(root, feedback_path=feedback_path)}
    if feedback_id not in existing:
        raise KeyError(f"Feedback item '{feedback_id}' not found")

    now_ns = time.time_ns()
    ts = dt.datetime.fromtimestamp(now_ns / 1_000_000_000.0, tz=dt.UTC).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    update: dict[str, Any] = {
        "schema_version": TELEMETRY_SCHEMA_VERSION,
        "op": "resolve",
        "id": feedback_id,
        "ts": ts,
    }
    cleaned_res = _clean_text(resolution, max_len=500)
    if cleaned_res is not None:
        update["resolution"] = cleaned_res

    path = feedback_path or resolve_feedback_path(root)
    with _WRITE_LOCK, path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(update, ensure_ascii=True) + "\n")

    updated = dict(existing[feedback_id])
    updated["status"] = "resolved"
    updated["resolved_at"] = ts
    if cleaned_res is not None:
        updated["resolution"] = cleaned_res
    return updated


def load_events(
    root: Path,
    *,
    days: int | None = None,
    now: dt.datetime | None = None,
    log_path: Path | None = None,
) -> list[dict[str, Any]]:
    return _load_jsonl_records(log_path or resolve_log_path(root), days=days, now=now)
