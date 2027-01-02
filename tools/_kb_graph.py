"""Compatibility re-export shim for ``kb_core._kb_graph``."""

from __future__ import annotations

from kb_core._kb_graph import (
    MAX_COMMUNITY_DISPLAY,
    MIN_BETWEENNESS_NODES,
    assemble_bootstrap,
    assemble_bootstrap_from_data,
    build_adjacency,
    build_sqlite_index,
    build_sqlite_index_bytes,
    compile_graph_data,
    compute_betweenness,
    compute_pagerank,
    detect_communities,
    populate_fts5_index,
    render_graph_report,
    topological_depends_on,
    write_compiled_artifacts,
)

__all__ = [
    "MAX_COMMUNITY_DISPLAY",
    "MIN_BETWEENNESS_NODES",
    "assemble_bootstrap",
    "assemble_bootstrap_from_data",
    "build_adjacency",
    "build_sqlite_index",
    "build_sqlite_index_bytes",
    "compile_graph_data",
    "compute_betweenness",
    "compute_pagerank",
    "detect_communities",
    "populate_fts5_index",
    "render_graph_report",
    "topological_depends_on",
    "write_compiled_artifacts",
]
