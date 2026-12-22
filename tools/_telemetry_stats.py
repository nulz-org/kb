"""Usage telemetry analytics, session behavioral signals, and gap detection."""

from __future__ import annotations

import collections
import datetime as dt
import json
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from _telemetry_otlp import resolve_otlp_traces_endpoint

if TYPE_CHECKING:
    from pathlib import Path

DEFAULT_LOW_SCORE_THRESHOLD = 4.0
ACTIONABLE_FEEDBACK_VERDICTS = frozenset({"partial", "missing", "inaccurate"})
MIN_REFORMULATION_STREAK = 2
SEARCH_TOOLS = frozenset(
    {
        "engine_calibration_kb_search_topics",
        "engine_calibration_kb_diagnose_symptom",
        "engine_calibration_kb_search_manuals",
    }
)


def _parse_iso_utc(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 2)
    frac = idx - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)


def _load_jsonl_records(
    path: Path,
    *,
    days: int | None = None,
    now: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    cutoff: dt.datetime | None = None
    if days is not None:
        ref_now = now or dt.datetime.now(tz=dt.UTC)
        cutoff = ref_now - dt.timedelta(days=days)

    events: list[dict[str, Any]] = []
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
            if cutoff is not None:
                ts_dt = _parse_iso_utc(str(obj.get("ts", "")))
                if ts_dt is None or ts_dt < cutoff:
                    continue
            events.append(obj)
    return events


@dataclass
class _SessionBehaviorState:
    manual_fallbacks: list[dict[str, Any]] = field(default_factory=list)
    reformulations: list[dict[str, Any]] = field(default_factory=list)
    abandoned_top_ids: collections.Counter[str] = field(default_factory=collections.Counter)
    nonempty_searches: int = 0
    clicked_searches: int = 0
    total_topic_searches: int = 0


def _flush_reformulation_streak(
    state: _SessionBehaviorState,
    sid: str,
    streak_queries: list[str],
) -> None:
    if len(streak_queries) >= MIN_REFORMULATION_STREAK:
        state.reformulations.append(
            {
                "session_id": sid,
                "queries": list(streak_queries),
                "attempts": len(streak_queries),
            }
        )
    streak_queries.clear()


def _scan_search_followups(
    state: _SessionBehaviorState,
    sid: str,
    query: str,
    top_id: str,
    followups: list[dict[str, Any]],
) -> None:
    opened_any_topic = False
    opened_top_id = False
    fallback_recorded = False
    for nxt in followups:
        ntool = str(nxt.get("gen_ai.tool.name") or "")
        if ntool == "engine_calibration_kb_search_topics":
            break
        if ntool == "engine_calibration_kb_get_topic":
            opened_any_topic = True
            if str(nxt.get("kb.topic_id") or "") == top_id:
                opened_top_id = True
        elif ntool == "engine_calibration_kb_search_manuals" and not fallback_recorded:
            fallback_recorded = True
            state.manual_fallbacks.append(
                {
                    "session_id": sid,
                    "search_query": query,
                    "manual_query": str(nxt.get("kb.query") or "").strip(),
                    "top_id": top_id,
                }
            )
    if opened_top_id or opened_any_topic:
        state.clicked_searches += 1
    else:
        state.abandoned_top_ids[top_id] += 1


def _analyze_one_session(
    state: _SessionBehaviorState,
    sid: str,
    sevents: list[dict[str, Any]],
) -> None:
    streak_queries: list[str] = []
    for idx, ev in enumerate(sevents):
        tool = str(ev.get("gen_ai.tool.name") or "")
        if tool == "engine_calibration_kb_search_topics":
            state.total_topic_searches += 1
            query = str(ev.get("kb.query") or "").strip()
            if query:
                streak_queries.append(query)
            hit_count = ev.get("kb.hit_count")
            top_id = str(ev.get("kb.top_id") or "")
            if isinstance(hit_count, int) and hit_count > 0 and top_id:
                state.nonempty_searches += 1
                _scan_search_followups(state, sid, query, top_id, sevents[idx + 1 : idx + 7])
        elif tool == "engine_calibration_kb_get_topic":
            _flush_reformulation_streak(state, sid, streak_queries)
        elif tool == "engine_calibration_kb_search_manuals":
            if idx > 0:
                prev = sevents[idx - 1]
                if (
                    prev.get("gen_ai.tool.name") == "engine_calibration_kb_search_topics"
                    and prev.get("kb.hit_count") == 0
                ):
                    state.manual_fallbacks.append(
                        {
                            "session_id": sid,
                            "search_query": str(prev.get("kb.query") or "").strip(),
                            "manual_query": str(ev.get("kb.query") or "").strip(),
                            "top_id": "",
                        }
                    )
            _flush_reformulation_streak(state, sid, streak_queries)

    _flush_reformulation_streak(state, sid, streak_queries)


def _analyze_session_behaviors(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Detect KB -> manual fallbacks, query reformulations, and top-1 abandon rate."""
    by_session: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for ev in events:
        if ev.get("status") == "error":
            continue
        sid = str(ev.get("session_id") or "")
        if sid:
            by_session[sid].append(ev)

    state = _SessionBehaviorState()
    for sid, sevents in by_session.items():
        _analyze_one_session(state, sid, sevents)

    abandon_count = state.nonempty_searches - state.clicked_searches
    abandon_rate = (
        round((abandon_count / state.nonempty_searches) * 100.0, 1)
        if state.nonempty_searches
        else 0.0
    )
    reform_searches = sum(r["attempts"] - 1 for r in state.reformulations)
    reform_rate = (
        round((reform_searches / state.total_topic_searches) * 100.0, 1)
        if state.total_topic_searches
        else 0.0
    )

    return {
        "manual_fallbacks": state.manual_fallbacks,
        "query_reformulations": state.reformulations,
        "nonempty_searches": state.nonempty_searches,
        "clicked_searches": state.clicked_searches,
        "abandoned_searches": abandon_count,
        "top1_abandon_rate_pct": abandon_rate,
        "top1_click_through_pct": (
            round(100.0 - abandon_rate, 1) if state.nonempty_searches else None
        ),
        "reformulation_rate_pct": reform_rate if state.total_topic_searches else None,
        "abandoned_top_ids": [
            {"topic_id": tid, "count": cnt}
            for tid, cnt in sorted(state.abandoned_top_ids.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    }


@dataclass
class _UsageAccumulator:
    low_score_threshold: float
    sessions: set[str] = field(default_factory=set)
    channels: collections.Counter[str] = field(default_factory=collections.Counter)
    latencies: list[float] = field(default_factory=list)
    total_bytes: int = 0
    error_count: int = 0
    tool_calls: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: collections.defaultdict(list)
    )
    topic_reads: dict[str, dict[str, int]] = field(
        default_factory=lambda: collections.defaultdict(
            lambda: {"total": 0, "l0": 0, "l1": 0, "l2": 0}
        )
    )
    calc_counts: collections.Counter[str] = field(default_factory=collections.Counter)
    zero_hits: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    low_scores: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    unreachable_paths: collections.Counter[tuple[str, str]] = field(
        default_factory=collections.Counter
    )
    error_groups: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    total_search_calls: int = 0
    total_zero_hit_calls: int = 0
    session_l1_seen: dict[str, set[str]] = field(
        default_factory=lambda: collections.defaultdict(set)
    )
    session_escalated: set[tuple[str, str]] = field(default_factory=set)
    l1_reads_by_topic: collections.Counter[str] = field(default_factory=collections.Counter)
    l1_to_l2_by_topic: collections.Counter[str] = field(default_factory=collections.Counter)


def _record_error_event(acc: _UsageAccumulator, tool: str, ev: dict[str, Any]) -> None:
    acc.error_count += 1
    err_type = str(ev.get("error.type") or "ToolError")
    target = str(
        ev.get("kb.topic_id")
        or ev.get("kb.calculator")
        or ev.get("kb.query")
        or ev.get("kb.resource_uri")
        or "-"
    )
    ekey = (tool, err_type, target)
    grp = acc.error_groups.setdefault(
        ekey,
        {
            "tool": tool,
            "error_type": err_type,
            "target": target,
            "count": 0,
            "sample_message": "",
        },
    )
    grp["count"] += 1
    if not grp["sample_message"] and ev.get("error.message"):
        grp["sample_message"] = str(ev["error.message"])


def _record_topic_read(acc: _UsageAccumulator, sid: str, ev: dict[str, Any]) -> None:
    tid = str(ev.get("kb.topic_id") or "")
    lvl = str(ev.get("kb.level") or "l1")
    if not tid:
        return
    acc.topic_reads[tid]["total"] += 1
    if lvl in ("l0", "l1", "l2"):
        acc.topic_reads[tid][lvl] += 1
    if lvl == "l1":
        acc.l1_reads_by_topic[tid] += 1
        if sid:
            acc.session_l1_seen[sid].add(tid)
    elif (
        lvl == "l2"
        and sid
        and tid in acc.session_l1_seen[sid]
        and (sid, tid) not in acc.session_escalated
    ):
        acc.session_escalated.add((sid, tid))
        acc.l1_to_l2_by_topic[tid] += 1


def _record_search_event(acc: _UsageAccumulator, tool: str, ev: dict[str, Any]) -> None:
    query = str(ev.get("kb.query") or "").strip()
    hit_count = ev.get("kb.hit_count")
    if not query or not isinstance(hit_count, int):
        return
    top_score = ev.get("kb.top_score")
    top_id = ev.get("kb.top_id")
    acc.total_search_calls += 1
    qkey = (tool, query.lower())
    if hit_count == 0:
        acc.total_zero_hit_calls += 1
        rec = acc.zero_hits.setdefault(
            qkey,
            {
                "tool": tool,
                "query": query,
                "count": 0,
                "last_ts": str(ev.get("ts") or ""),
            },
        )
        rec["count"] += 1
        rec["last_ts"] = str(ev.get("ts") or rec["last_ts"])
    elif (
        tool == "engine_calibration_kb_search_topics"
        and isinstance(top_score, (int, float))
        and float(top_score) < acc.low_score_threshold
    ):
        rec = acc.low_scores.setdefault(
            qkey,
            {
                "tool": tool,
                "query": query,
                "count": 0,
                "score_sum": 0.0,
                "top_id": str(top_id or ""),
            },
        )
        rec["count"] += 1
        rec["score_sum"] += float(top_score)
        if top_id:
            rec["top_id"] = str(top_id)


def _record_success_event(acc: _UsageAccumulator, sid: str, tool: str, ev: dict[str, Any]) -> None:
    if tool == "engine_calibration_kb_get_topic":
        _record_topic_read(acc, sid, ev)
    elif tool == "engine_calibration_kb_calculate":
        cname = str(ev.get("kb.calculator") or "")
        if cname and cname != "list":
            acc.calc_counts[cname] += 1
    elif tool in SEARCH_TOOLS:
        _record_search_event(acc, tool, ev)
    elif (
        tool == "engine_calibration_kb_find_causal_path" and ev.get("kb.path_mode") == "unreachable"
    ):
        src = str(ev.get("kb.from_id") or "")
        dst = str(ev.get("kb.to_id") or "")
        if src and dst:
            acc.unreachable_paths[(src, dst)] += 1


def _ingest_event(acc: _UsageAccumulator, ev: dict[str, Any]) -> None:
    sid = str(ev.get("session_id") or "")
    if sid:
        acc.sessions.add(sid)
    acc.channels[str(ev.get("kb.channel") or "unknown")] += 1

    dur = ev.get("duration_ms")
    if isinstance(dur, (int, float)):
        acc.latencies.append(float(dur))

    rbytes = ev.get("kb.response_bytes")
    if isinstance(rbytes, int):
        acc.total_bytes += rbytes

    tool = str(ev.get("gen_ai.tool.name") or "unknown")
    acc.tool_calls[tool].append(ev)

    if ev.get("status") == "error":
        _record_error_event(acc, tool, ev)
        return

    _record_success_event(acc, sid, tool, ev)


def _build_by_tool(tool_calls: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    by_tool: list[dict[str, Any]] = []
    for tname in sorted(tool_calls.keys(), key=lambda k: (-len(tool_calls[k]), k)):
        items = tool_calls[tname]
        t_lats = [
            float(x["duration_ms"]) for x in items if isinstance(x.get("duration_ms"), (int, float))
        ]
        t_bytes = [
            int(x["kb.response_bytes"])
            for x in items
            if isinstance(x.get("kb.response_bytes"), int)
        ]
        t_errs = sum(1 for x in items if x.get("status") == "error")
        by_tool.append(
            {
                "tool": tname,
                "calls": len(items),
                "errors": t_errs,
                "avg_ms": round(sum(t_lats) / len(t_lats), 2) if t_lats else 0.0,
                "p95_ms": _percentile(t_lats, 95.0),
                "avg_response_bytes": round(sum(t_bytes) / len(t_bytes)) if t_bytes else 0,
            }
        )
    return by_tool


def _build_suggestions(gaps: dict[str, Any]) -> list[str]:
    suggestions: list[str] = []
    suggestions.extend(
        f"[feedback {item['id']} ({item['verdict']})"
        f"{' on `' + item['topic_id'] + '`' if item.get('topic_id') else ''}] {item['note']}"
        for item in gaps["open_feedback"][:5]
    )
    suggestions.extend(
        f"Add keywords, synonym coverage, or a new topic for zero-hit {item['tool']} "
        f"query '{item['query']}' ({item['count']}x), then lock it in bench/queries.toml."
        for item in gaps["zero_hit_queries"][:5]
    )
    suggestions.extend(
        f"Distill raw-manual lookup '{item['manual_query']}' into KB card after "
        f"search '{item['search_query']}'"
        + (f" (top='{item['top_id']}')" if item["top_id"] else " (zero-hit)")
        + "."
        for item in gaps["manual_fallbacks"][:3]
    )
    suggestions.extend(
        f"Improve search discoverability for reformulated query chain: "
        f"{' -> '.join(item['queries'][:4])}."
        for item in gaps["query_reformulations"][:3]
    )
    suggestions.extend(
        f"Review missing typed graph edge(s) connecting '{item['from_id']}' -> "
        f"'{item['to_id']}' ({item['count']}x unreachable)."
        for item in gaps["unreachable_paths"][:3]
    )
    suggestions.extend(
        f"Promote key formulas or invariants into L1 for '{item['topic_id']}' "
        f"({item['l1_to_l2_escalations']}/{item['l1_reads']} L1->L2 escalations)."
        for item in gaps["high_escalation_topics"][:3]
    )
    suggestions.extend(
        f"Improve search ranking/keywords for low-score query '{item['query']}' "
        f"(avg score {item['avg_top_score']}, top='{item['top_id']}')."
        for item in gaps["low_score_queries"][:3]
    )
    suggestions.extend(
        f"Investigate repeated {item['error_type']} in {item['tool']} "
        f"(target='{item['target']}', {item['count']}x)."
        for item in gaps["errors"][:3]
    )
    return suggestions


def analyze_usage(
    events: list[dict[str, Any]],
    *,
    days: int | None = None,
    low_score_threshold: float = DEFAULT_LOW_SCORE_THRESHOLD,
    all_topic_ids: set[str] | None = None,
    feedback: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    acc = _UsageAccumulator(low_score_threshold=low_score_threshold)
    for ev in events:
        _ingest_event(acc, ev)

    behaviors = _analyze_session_behaviors(events)
    total = len(events)

    fb_items = feedback or []
    fb_by_verdict: collections.Counter[str] = collections.Counter(
        str(r.get("verdict") or "unknown") for r in fb_items
    )
    open_fb = [
        r
        for r in fb_items
        if r.get("status") == "open" and r.get("verdict") in ACTIONABLE_FEEDBACK_VERDICTS
    ]
    resolved_fb_count = sum(1 for r in fb_items if r.get("status") == "resolved")
    helpful_rate = (
        round((fb_by_verdict.get("helpful", 0) / len(fb_items)) * 100.0, 1) if fb_items else None
    )

    top_topics = [
        {
            "topic_id": tid,
            "total": counts["total"],
            "l0": counts["l0"],
            "l1": counts["l1"],
            "l2": counts["l2"],
            "l1_to_l2_escalations": acc.l1_to_l2_by_topic.get(tid, 0),
        }
        for tid, counts in sorted(acc.topic_reads.items(), key=lambda kv: (-kv[1]["total"], kv[0]))[
            :15
        ]
    ]

    high_escalation_topics = [
        {
            "topic_id": tid,
            "l1_reads": (l1_n := acc.l1_reads_by_topic.get(tid, esc)),
            "l1_to_l2_escalations": esc,
            "escalation_rate_pct": round((esc / l1_n) * 100.0, 1) if l1_n else 0.0,
        }
        for tid, esc in sorted(acc.l1_to_l2_by_topic.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    total_l1_reads = sum(acc.l1_reads_by_topic.values())
    total_escalations = sum(acc.l1_to_l2_by_topic.values())
    l1_sufficiency_pct = (
        round((1.0 - (total_escalations / total_l1_reads)) * 100.0, 1) if total_l1_reads else None
    )
    search_hit_rate_pct = (
        round(
            ((acc.total_search_calls - acc.total_zero_hit_calls) / acc.total_search_calls) * 100.0,
            1,
        )
        if acc.total_search_calls
        else None
    )

    zero_hit_list = sorted(acc.zero_hits.values(), key=lambda x: (-x["count"], x["query"]))
    low_score_list = [
        {
            "tool": v["tool"],
            "query": v["query"],
            "count": v["count"],
            "top_id": v["top_id"],
            "avg_top_score": round(v["score_sum"] / v["count"], 2),
        }
        for v in sorted(
            acc.low_scores.values(), key=lambda x: (-x["count"], x["score_sum"] / x["count"])
        )
    ]
    unreachable_list = [
        {"from_id": k[0], "to_id": k[1], "count": cnt}
        for k, cnt in sorted(acc.unreachable_paths.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    error_list = sorted(
        acc.error_groups.values(),
        key=lambda x: (-x["count"], x["tool"], x["error_type"], x["target"]),
    )

    gaps: dict[str, Any] = {
        "low_score_threshold": low_score_threshold,
        "open_feedback": open_fb,
        "zero_hit_queries": zero_hit_list,
        "low_score_queries": low_score_list,
        "manual_fallbacks": behaviors["manual_fallbacks"],
        "query_reformulations": behaviors["query_reformulations"],
        "abandoned_top_ids": behaviors["abandoned_top_ids"],
        "unreachable_paths": unreachable_list,
        "high_escalation_topics": high_escalation_topics,
        "errors": error_list,
    }
    gaps["suggestions"] = _build_suggestions(gaps)

    coverage: dict[str, Any] | None = None
    if all_topic_ids is not None:
        used_topics = set(acc.topic_reads.keys()) & all_topic_ids
        coverage = {
            "total_topics": len(all_topic_ids),
            "read_topics": len(used_topics),
            "coverage_pct": (
                round((len(used_topics) / len(all_topic_ids)) * 100.0, 1) if all_topic_ids else 0.0
            ),
        }

    return {
        "window_days": days,
        "overview": {
            "total_events": total,
            "unique_sessions": len(acc.sessions),
            "channels": dict(sorted(acc.channels.items())),
            "errors": acc.error_count,
            "error_rate_pct": round((acc.error_count / total) * 100.0, 2) if total else 0.0,
            "latency_ms": {
                "avg": round(sum(acc.latencies) / len(acc.latencies), 2) if acc.latencies else 0.0,
                "p50": _percentile(acc.latencies, 50.0),
                "p95": _percentile(acc.latencies, 95.0),
                "max": round(max(acc.latencies), 2) if acc.latencies else 0.0,
            },
            "total_response_bytes": acc.total_bytes,
            "otlp_endpoint_configured": resolve_otlp_traces_endpoint() is not None,
        },
        "effectiveness": {
            "search_hit_rate_pct": search_hit_rate_pct,
            "l1_sufficiency_pct": l1_sufficiency_pct,
            "top1_click_through_pct": behaviors["top1_click_through_pct"],
            "top1_abandon_rate_pct": (
                behaviors["top1_abandon_rate_pct"] if behaviors["nonempty_searches"] else None
            ),
            "reformulation_rate_pct": behaviors["reformulation_rate_pct"],
            "manual_fallback_count": len(behaviors["manual_fallbacks"]),
            "feedback_helpful_rate_pct": helpful_rate,
        },
        "feedback": {
            "total": len(fb_items),
            "open": len(open_fb),
            "resolved": resolved_fb_count,
            "by_verdict": dict(sorted(fb_by_verdict.items())),
            "open_items": open_fb,
        },
        "coverage": coverage,
        "by_tool": _build_by_tool(acc.tool_calls),
        "top_topics": top_topics,
        "top_calculators": [
            {"calculator": k, "calls": v}
            for k, v in sorted(acc.calc_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "gaps": gaps,
    }
