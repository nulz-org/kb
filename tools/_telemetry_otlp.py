"""Zero-dependency OTLP/HTTP JSON trace, metric, and log builders and dispatcher."""

from __future__ import annotations

import collections
import http.client
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

SERVICE_VERSION = "1.0.0"
SCOPE_NAME = "engine_calibration_kb.telemetry"
DEFAULT_SERVICE_NAME = "engine-calibration-kb"
DEFAULT_OTLP_TIMEOUT_S = 1.5
HTTP_OK_MIN = 200
HTTP_OK_MAX = 300
ALLOWED_OTLP_SCHEMES = frozenset({"http", "https"})

_COUNTER_LOCK = threading.Lock()
_PROCESS_START_NS = time.time_ns()
_PROCESS_SESSION_ID = secrets.token_hex(8)
_COUNTERS: dict[tuple[str, tuple[tuple[str, str], ...]], int] = collections.defaultdict(int)
_TRACEPARENT_RE = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")


def get_session_id() -> str:
    env_sid = os.environ.get("ENGINE_KB_SESSION_ID") or os.environ.get("OTEL_SESSION_ID")
    if env_sid is not None and env_sid.strip():
        return env_sid.strip()
    return _PROCESS_SESSION_ID


def parse_traceparent(raw: str | None) -> tuple[str | None, str | None]:
    """Parse W3C traceparent header -> (trace_id, parent_span_id) or (None, None)."""
    if raw is None or not raw:
        return None, None
    m = _TRACEPARENT_RE.match(raw.strip().lower())
    if m is None:
        return None, None
    trace_id = str(m.group(1))
    parent_span_id = str(m.group(2))
    if trace_id == "0" * 32 or parent_span_id == "0" * 16:
        return None, None
    return trace_id, parent_span_id


def parse_kv_env(raw: str | None) -> dict[str, str]:
    """Parse OpenTelemetry comma-separated key=value environment variables."""
    out: dict[str, str] = {}
    if raw is None or not raw:
        return out
    for part in raw.split(","):
        item = part.strip()
        if not item or "=" not in item:
            continue
        k, v = item.split("=", 1)
        key = urllib.parse.unquote(k.strip())
        val = urllib.parse.unquote(v.strip())
        if key:
            out[key] = val
    return out


def _resolve_otlp_signal_endpoint(signal_env: str, suffix: str) -> str | None:
    specific = os.environ.get(signal_env, "").strip()
    if specific:
        return specific
    base_ep = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if not base_ep:
        return None
    base_ep = base_ep.rstrip("/")
    if base_ep.endswith(suffix):
        return base_ep
    return f"{base_ep}{suffix}"


def resolve_otlp_traces_endpoint() -> str | None:
    """Resolve OTLP/HTTP traces URL per OpenTelemetry specification."""
    return _resolve_otlp_signal_endpoint("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "/v1/traces")


def resolve_otlp_metrics_endpoint() -> str | None:
    """Resolve OTLP/HTTP metrics URL per OpenTelemetry specification."""
    return _resolve_otlp_signal_endpoint("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "/v1/metrics")


def resolve_otlp_logs_endpoint() -> str | None:
    """Resolve OTLP/HTTP logs URL per OpenTelemetry specification."""
    return _resolve_otlp_signal_endpoint("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "/v1/logs")


def resolve_otlp_headers(
    signal_headers_env: str = "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
) -> dict[str, str]:
    headers = parse_kv_env(os.environ.get("OTEL_EXPORTER_OTLP_HEADERS"))
    headers.update(parse_kv_env(os.environ.get(signal_headers_env)))
    return headers


def resolve_service_name() -> str:
    raw = os.environ.get("OTEL_SERVICE_NAME", "").strip()
    return raw or DEFAULT_SERVICE_NAME


def resolve_otlp_timeout() -> float:
    raw = os.environ.get("ENGINE_KB_OTLP_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
        except ValueError:
            pass
        else:
            if val > 0.0:
                return val
    return DEFAULT_OTLP_TIMEOUT_S


def _otel_attr(key: str, value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _build_resource_attributes(service_name: str, session_id: str) -> list[dict[str, Any]]:
    res_attrs_map: dict[str, str] = {
        "service.name": service_name,
        "service.version": SERVICE_VERSION,
        "service.instance.id": session_id,
    }
    res_attrs_map.update(parse_kv_env(os.environ.get("OTEL_RESOURCE_ATTRIBUTES")))
    return [{"key": k, "value": {"stringValue": v}} for k, v in res_attrs_map.items()]


def _inc_counter(metric_name: str, labels: dict[str, str]) -> int:
    key = (metric_name, tuple(sorted(labels.items())))
    with _COUNTER_LOCK:
        _COUNTERS[key] += 1
        return _COUNTERS[key]


def build_otlp_payload(
    event: dict[str, Any],
    *,
    start_ns: int,
    end_ns: int,
    parent_span_id: str | None = None,
) -> dict[str, Any]:
    """Build an OTLP/HTTP JSON ExportTraceServiceRequest payload for one span."""
    service_name = str(event.get("service.name") or resolve_service_name())
    session_id = str(event.get("session_id") or get_session_id())
    resource_attributes = _build_resource_attributes(service_name, session_id)

    op_name = str(event.get("gen_ai.operation.name", "execute_tool"))
    tool_name = str(event.get("gen_ai.tool.name", "unknown"))
    span_name = f"{op_name} {tool_name}"
    channel = str(event.get("kb.channel", "cli"))
    # OTLP SpanKind: 1 = INTERNAL, 2 = SERVER
    span_kind = 2 if channel == "mcp" else 1

    skip_keys = {
        "schema_version",
        "ts",
        "trace_id",
        "span_id",
        "parent_span_id",
        "service.name",
        "duration_ms",
        "status",
        "error.message",
    }
    span_attributes: list[dict[str, Any]] = []
    for key, val in event.items():
        if key in skip_keys:
            continue
        attr_key = "session.id" if key == "session_id" else key
        entry = _otel_attr(attr_key, val)
        if entry is not None:
            span_attributes.append(entry)

    is_error = event.get("status") == "error"
    status_obj: dict[str, Any] = {"code": 2 if is_error else 1}
    if is_error and event.get("error.message"):
        status_obj["message"] = str(event["error.message"])[:512]

    span: dict[str, Any] = {
        "traceId": str(event["trace_id"]),
        "spanId": str(event["span_id"]),
        "name": span_name,
        "kind": span_kind,
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": span_attributes,
        "status": status_obj,
    }
    if parent_span_id is not None and parent_span_id:
        span["parentSpanId"] = parent_span_id

    return {
        "resourceSpans": [
            {
                "resource": {"attributes": resource_attributes},
                "scopeSpans": [
                    {
                        "scope": {
                            "name": SCOPE_NAME,
                            "version": SERVICE_VERSION,
                        },
                        "spans": [span],
                    }
                ],
            }
        ]
    }


def build_otlp_metrics_payload(
    *,
    service_name: str,
    session_id: str,
    ts_ns: int,
    metrics: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build an OTLP/HTTP JSON ExportMetricsServiceRequest payload."""
    _ = ts_ns
    resource_attributes = _build_resource_attributes(service_name, session_id)
    return {
        "resourceMetrics": [
            {
                "resource": {"attributes": resource_attributes},
                "scopeMetrics": [
                    {
                        "scope": {
                            "name": SCOPE_NAME,
                            "version": SERVICE_VERSION,
                        },
                        "metrics": metrics,
                    }
                ],
            }
        ]
    }


def _cumulative_counter_metric(
    name: str,
    *,
    labels: dict[str, str],
    ts_ns: int,
    unit: str = "1",
) -> dict[str, Any]:
    val = _inc_counter(name, labels)
    start_ns = min(_PROCESS_START_NS, ts_ns)
    attrs = [{"key": k, "value": {"stringValue": v}} for k, v in sorted(labels.items())]
    return {
        "name": name,
        "unit": unit,
        "sum": {
            "aggregationTemporality": 2,  # CUMULATIVE (Prometheus-compatible)
            "isMonotonic": True,
            "dataPoints": [
                {
                    "attributes": attrs,
                    "startTimeUnixNano": str(start_ns),
                    "timeUnixNano": str(ts_ns),
                    "asInt": str(val),
                }
            ],
        },
    }


def _gauge_metric(
    name: str,
    *,
    value: float,
    labels: dict[str, str],
    ts_ns: int,
    unit: str = "ms",
) -> dict[str, Any]:
    attrs = [{"key": k, "value": {"stringValue": v}} for k, v in sorted(labels.items())]
    return {
        "name": name,
        "unit": unit,
        "gauge": {
            "dataPoints": [
                {
                    "attributes": attrs,
                    "timeUnixNano": str(ts_ns),
                    "asDouble": float(value),
                }
            ]
        },
    }


def build_otlp_log_payload(  # noqa: PLR0913
    *,
    service_name: str,
    session_id: str,
    ts_ns: int,
    body: str,
    attributes: dict[str, Any],
    is_error: bool = False,
) -> dict[str, Any]:
    """Build an OTLP/HTTP JSON ExportLogsServiceRequest payload for one log record."""
    resource_attributes = _build_resource_attributes(service_name, session_id)
    log_attrs: list[dict[str, Any]] = []
    for key, val in attributes.items():
        entry = _otel_attr(key, val)
        if entry is not None:
            log_attrs.append(entry)
    return {
        "resourceLogs": [
            {
                "resource": {"attributes": resource_attributes},
                "scopeLogs": [
                    {
                        "scope": {
                            "name": SCOPE_NAME,
                            "version": SERVICE_VERSION,
                        },
                        "logRecords": [
                            {
                                "timeUnixNano": str(ts_ns),
                                "observedTimeUnixNano": str(ts_ns),
                                "severityNumber": 17 if is_error else 9,
                                "severityText": "ERROR" if is_error else "INFO",
                                "body": {"stringValue": body[:512]},
                                "attributes": log_attrs,
                            }
                        ],
                    }
                ],
            }
        ]
    }


def export_otlp_span(
    endpoint: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> bool:
    """POST one OTLP/HTTP JSON payload (traces, metrics, or logs). Returns True on 2xx."""
    scheme = urllib.parse.urlparse(endpoint).scheme.lower()
    if scheme not in ALLOWED_OTLP_SCHEMES:
        return False
    try:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    except (TypeError, ValueError):
        return False
    req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers is not None:
        req_headers.update(headers)
    req = urllib.request.Request(endpoint, data=body, headers=req_headers, method="POST")  # noqa: S310
    eff_timeout = timeout if timeout is not None else resolve_otlp_timeout()
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:  # noqa: S310
            return HTTP_OK_MIN <= int(getattr(resp, "status", HTTP_OK_MIN)) < HTTP_OK_MAX
    except (OSError, ValueError, http.client.HTTPException, urllib.error.URLError):
        return False


def _dispatch_otlp(
    posts: list[tuple[str, dict[str, Any], dict[str, str]]],
    *,
    background: bool,
) -> None:
    if not posts:
        return
    sync_override = os.environ.get("ENGINE_KB_OTLP_SYNC", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    def _run() -> None:
        for url, payload, hdrs in posts:
            export_otlp_span(url, payload, headers=hdrs)

    if background and not sync_override:
        threading.Thread(target=_run, daemon=True).start()
    else:
        _run()
