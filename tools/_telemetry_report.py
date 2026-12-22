"""Markdown report formatter for KB usage telemetry and improvement-loop gaps."""

from __future__ import annotations

from typing import Any


def _fmt_pct(val: float | None) -> str:
    return f"{val:.1f}%" if val is not None else "n/a"


def _append_overview_sections(lines: list[str], report: dict[str, Any]) -> None:
    ov = report["overview"]
    fb = report["feedback"]
    eff = report["effectiveness"]
    ch_str = ", ".join(f"{k}={v}" for k, v in ov["channels"].items()) or "none"
    lat = ov["latency_ms"]
    otlp_state = "enabled" if ov["otlp_endpoint_configured"] else "off"

    lines.extend(
        [
            "",
            "## Overview",
            (
                f"- Events: {ov['total_events']} | Sessions: {ov['unique_sessions']}"
                f" | Channels: {ch_str}"
            ),
            f"- Errors: {ov['errors']} ({ov['error_rate_pct']}%) | CLI OTLP env: {otlp_state}",
            (
                f"- Latency (ms): avg={lat['avg']}, p50={lat['p50']},"
                f" p95={lat['p95']}, max={lat['max']}"
            ),
            f"- Total response payload: {ov['total_response_bytes'] / 1024:.1f} KB",
        ]
    )
    cov = report.get("coverage")
    if cov:
        lines.append(
            f"- Topic read coverage: {cov['read_topics']}/{cov['total_topics']}"
            f" ({cov['coverage_pct']}%)"
        )

    lines.extend(
        [
            "",
            "## Effectiveness Signals",
            (
                f"- Search hit rate: {_fmt_pct(eff['search_hit_rate_pct'])} | "
                f"Top-1 click-through: {_fmt_pct(eff['top1_click_through_pct'])} | "
                f"Query reformulation rate: {_fmt_pct(eff['reformulation_rate_pct'])}"
            ),
            (
                f"- L1 sufficiency (no L2 escalation): {_fmt_pct(eff['l1_sufficiency_pct'])} | "
                f"KB -> manual fallbacks: {eff['manual_fallback_count']}"
            ),
            (
                f"- Explicit feedback: total={fb['total']} (open={fb['open']},"
                f" resolved={fb['resolved']},"
                f" helpful rate={_fmt_pct(eff['feedback_helpful_rate_pct'])})"
            ),
        ]
    )

    if report["by_tool"]:
        lines.extend(
            [
                "",
                "## By Tool",
                "| Tool | Calls | Errors | Avg ms | P95 ms | Avg KB |",
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        lines.extend(
            f"| `{row['tool']}` | {row['calls']} | {row['errors']} | "
            f"{row['avg_ms']:.2f} | {row['p95_ms']:.2f} | {row['avg_response_bytes'] / 1024:.1f} |"
            for row in report["by_tool"]
        )

    if report["top_topics"]:
        lines.extend(
            [
                "",
                "## Top Topics Read",
                "| Topic ID | Total | L0 | L1 | L2 | L1->L2 Esc |",
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        lines.extend(
            f"| `{row['topic_id']}` | {row['total']} | {row['l0']} | {row['l1']} | "
            f"{row['l2']} | {row['l1_to_l2_escalations']} |"
            for row in report["top_topics"]
        )

    if report["top_calculators"]:
        lines.extend(["", "## Top Calculators"])
        lines.extend(
            f"- `{row['calculator']}`: {row['calls']}" for row in report["top_calculators"]
        )


def _append_gap_list(
    lines: list[str],
    heading: str,
    entries: list[str],
) -> bool:
    if not entries:
        return False
    lines.append(f"\n### {heading}")
    lines.extend(entries)
    return True


def _append_gap_sections(lines: list[str], gaps: dict[str, Any]) -> None:
    lines.extend(["", "## Improvement Loop & Gaps"])

    gap_blocks: list[tuple[str, list[str]]] = [
        (
            "Open Explicit Feedback",
            [
                f"- `{item['id']}` [{item['verdict']}]"
                f"{' topic=`' + item['topic_id'] + '`' if item.get('topic_id') else ''}"
                f"{' query=`' + item['query'] + '`' if item.get('query') else ''}: {item['note']}"
                for item in gaps["open_feedback"][:20]
            ],
        ),
        (
            "Zero-Hit Queries",
            [
                f"- [{item['count']}x] `{item['tool']}`: `{item['query']}`"
                for item in gaps["zero_hit_queries"][:15]
            ],
        ),
        (
            "KB -> Manual Fallbacks (Same Session)",
            [
                f"- search `{item['search_query']}`"
                f"{' (top=`' + item['top_id'] + '`)' if item['top_id'] else ' (zero-hit)'}"
                f" -> manual `{item['manual_query']}`"
                for item in gaps["manual_fallbacks"][:15]
            ],
        ),
        (
            "Query Reformulation Chains",
            [
                f"- [{item['attempts']}x] {' -> '.join(f'`{q}`' for q in item['queries'][:5])}"
                for item in gaps["query_reformulations"][:15]
            ],
        ),
        (
            "Abandoned Search Top-1 Topics (Returned, Never Opened)",
            [
                f"- [{item['count']}x] `{item['topic_id']}`"
                for item in gaps["abandoned_top_ids"][:15]
            ],
        ),
        (
            f"Low-Score Queries (top_score < {gaps['low_score_threshold']})",
            [
                f"- [{item['count']}x] `{item['query']}` -> `{item['top_id']}` "
                f"(avg score {item['avg_top_score']})"
                for item in gaps["low_score_queries"][:15]
            ],
        ),
        (
            "Unreachable Graph Paths",
            [
                f"- [{item['count']}x] `{item['from_id']}` -> `{item['to_id']}`"
                for item in gaps["unreachable_paths"][:15]
            ],
        ),
        (
            "L1 -> L2 Escalations (Same Session)",
            [
                f"- `{item['topic_id']}`: {item['l1_to_l2_escalations']}/{item['l1_reads']} "
                f"({item['escalation_rate_pct']}%)"
                for item in gaps["high_escalation_topics"][:15]
            ],
        ),
        (
            "Errors",
            [
                f"- [{item['count']}x] `{item['tool']}` ({item['error_type']}, "
                f"target=`{item['target']}`)"
                f"{' -- ' + item['sample_message'] if item['sample_message'] else ''}"
                for item in gaps["errors"][:15]
            ],
        ),
    ]

    has_any_gap = False
    for heading, entries in gap_blocks:
        if _append_gap_list(lines, heading, entries):
            has_any_gap = True

    if not has_any_gap:
        lines.append(
            "- No coverage gaps, fallbacks, reformulations, escalations,"
            " feedback, or errors detected."
        )

    if gaps["suggestions"]:
        lines.extend(["", "### Suggested KB Improvements"])
        lines.extend(f"- {s}" for s in gaps["suggestions"])


def format_stats_report(report: dict[str, Any], *, gaps_only: bool = False) -> str:
    ov = report["overview"]
    fb = report["feedback"]
    window = (
        f"last {report['window_days']} day(s)" if report["window_days"] is not None else "all time"
    )
    lines: list[str] = [f"# Engine Calibration KB Usage Stats ({window})"]

    if ov["total_events"] == 0 and fb["total"] == 0:
        lines.append(
            "- No telemetry events or feedback recorded yet"
            " (logs/usage.jsonl, logs/feedback.jsonl)."
        )
        return "\n".join(lines)

    if not gaps_only:
        _append_overview_sections(lines, report)

    _append_gap_sections(lines, report["gaps"])
    return "\n".join(lines)
