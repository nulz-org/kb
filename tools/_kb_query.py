"""Compatibility re-export shim for ``kb_core._kb_query``."""

from __future__ import annotations

from kb_core._kb_query import (
    MIN_QUERY_TOKEN_LEN,
    connect_sqlite_readonly,
    diagnose_symptom,
    diagnose_symptom_data,
    ensure_index,
    extract_query_tokens,
    find_path,
    find_path_data,
    fts_direct_hits_from_conn,
    render_domains_list,
    render_topic_markdown,
    sanitize_fts_query,
    search_kb,
    search_topics_data,
    trace_impact,
    trace_impact_data,
)

__all__ = [
    "MIN_QUERY_TOKEN_LEN",
    "connect_sqlite_readonly",
    "diagnose_symptom",
    "diagnose_symptom_data",
    "ensure_index",
    "extract_query_tokens",
    "find_path",
    "find_path_data",
    "fts_direct_hits_from_conn",
    "render_domains_list",
    "render_topic_markdown",
    "sanitize_fts_query",
    "search_kb",
    "search_topics_data",
    "trace_impact",
    "trace_impact_data",
]
