"""Search (FTS5 + Personalized PageRank), impact tracing, pathfinding, and symptom diagnosis."""

from __future__ import annotations

import collections
import contextlib
import re
import sqlite3
from typing import TYPE_CHECKING, Any

from ._kb_graph import build_adjacency, build_sqlite_index, compute_pagerank
from ._kb_model import SEARCH_STOPWORDS, Edge, Topic, load_topics

if TYPE_CHECKING:
    from pathlib import Path

MIN_QUERY_TOKEN_LEN = 2


def extract_query_tokens(raw_query: str) -> list[str]:
    raw_tokens = [str(tok) for tok in re.findall(r"[A-Za-z0-9_]+", raw_query.lower())]
    filtered = [
        tok for tok in raw_tokens if tok not in SEARCH_STOPWORDS and len(tok) >= MIN_QUERY_TOKEN_LEN
    ]
    if filtered:
        return filtered
    return [tok for tok in raw_tokens if len(tok) >= 1]


def sanitize_fts_query(raw_query: str) -> str:
    tokens = extract_query_tokens(raw_query)
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"*' for tok in tokens)


def ensure_index(root: Path, topics: list[Topic]) -> Path:
    db_path = root / "build" / "index.sqlite"
    if not db_path.exists():
        build_sqlite_index(root, topics)
    return db_path


def connect_sqlite_readonly(db_path: Path) -> sqlite3.Connection:
    """Open ``db_path`` strictly read-only without creating lock, WAL, or SHM sidecar files."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True)


def fts_direct_hits_from_conn(
    conn: sqlite3.Connection,
    query: str,
    allowed_ids: set[str],
    topic_by_id: dict[str, Topic],
    *,
    limit: int,
) -> list[tuple[str, float]]:
    fts_q = sanitize_fts_query(query)
    if not fts_q:
        return []
    uniq_tokens = list(dict.fromkeys(extract_query_tokens(query)))
    hits: list[tuple[str, float]] = []
    rows = conn.execute(
        """
        SELECT id, bm25(
            topics_fts, 10.0, 8.0, 3.0, 2.0, 1.0, 4.0, 8.0, 5.0, 3.0, 1.0
        ) AS score
        FROM topics_fts
        WHERE topics_fts MATCH ?
        ORDER BY score ASC
        LIMIT ?
        """,
        (fts_q, max(limit * 4, 25)),
    ).fetchall()
    for tid, score in rows:
        if tid not in allowed_ids:
            continue
        t = topic_by_id[tid]
        base = float(-score)
        if uniq_tokens:
            head_hay = " ".join([t.id, t.title, " ".join(t.keywords)]).lower()
            body_hay = f"{head_hay} {t.summary_l0} {t.l1_body}".lower()
            head_hits = sum(1 for tok in uniq_tokens if re.search(rf"\b{re.escape(tok)}", head_hay))
            body_hits = sum(1 for tok in uniq_tokens if re.search(rf"\b{re.escape(tok)}", body_hay))
            coverage = body_hits / len(uniq_tokens)
            head_cov = head_hits / len(uniq_tokens)
            adjusted = base * (1.0 + 0.6 * coverage + 0.5 * head_cov)
        else:
            adjusted = base
        hits.append((tid, adjusted))
    hits.sort(key=lambda x: (-x[1], x[0]))
    return hits


def _fts_direct_hits(
    db_path: Path,
    query: str,
    allowed_ids: set[str],
    topic_by_id: dict[str, Topic],
    *,
    limit: int,
) -> list[tuple[str, float]]:
    if not sanitize_fts_query(query):
        return []
    with contextlib.closing(connect_sqlite_readonly(db_path)) as conn:
        return fts_direct_hits_from_conn(conn, query, allowed_ids, topic_by_id, limit=limit)


def _fallback_substring_hits(
    topics: list[Topic],
    uniq_tokens: list[str],
    allowed_ids: set[str],
) -> list[tuple[str, float]]:
    tokens = [tok for tok in uniq_tokens if len(tok) >= MIN_QUERY_TOKEN_LEN]
    hits: list[tuple[str, float]] = []
    for t in topics:
        if t.id not in allowed_ids:
            continue
        hay = " ".join([t.id, t.title, t.summary_l0, " ".join(t.keywords), t.full_body]).lower()
        matches = sum(1 for tok in tokens if tok in hay)
        if matches > 0:
            hits.append((t.id, float(matches)))
    hits.sort(key=lambda x: (-x[1], x[0]))
    return hits


def _explain_neighbor_link(
    tid: str,
    direct_ids: set[str],
    outgoing: dict[str, list[Edge]],
    incoming: dict[str, list[Edge]],
) -> str:
    for e in outgoing[tid]:
        if e.target in direct_ids:
            return f"{tid} --[{e.type}]--> {e.target}: {e.note}"
    for e in incoming[tid]:
        if e.source in direct_ids:
            return f"{e.source} --[{e.type}]--> {tid}: {e.note}"
    return "multi-hop graph neighbor"


def _expand_via_ppr(
    direct_hits: list[tuple[str, float]],
    topics: list[Topic],
    topic_by_id: dict[str, Topic],
    allowed_ids: set[str],
    *,
    expand_hops: int,
) -> list[dict[str, Any]]:
    if not direct_hits:
        return []
    direct_ids = {tid for tid, _ in direct_hits}
    outgoing, incoming, undirected = build_adjacency(topics)
    min_s = min(s for _, s in direct_hits)
    pers = {tid: (score - min_s + 1.0) for tid, score in direct_hits}
    ppr = compute_pagerank(undirected, damping=0.65, iterations=30, personalization=pers)
    candidates = [
        (tid, score)
        for tid, score in ppr.items()
        if tid not in direct_ids and tid in allowed_ids and score > 0.0
    ]
    candidates.sort(key=lambda x: (-x[1], x[0]))

    expanded: list[dict[str, Any]] = []
    for tid, score in candidates[:expand_hops]:
        t = topic_by_id[tid]
        expanded.append(
            {
                "id": t.id,
                "title": t.title,
                "domain": t.domain,
                "kind": t.kind,
                "ppr_score": round(score, 5),
                "summary_l0": t.summary_l0,
                "via": _explain_neighbor_link(tid, direct_ids, outgoing, incoming),
            }
        )
    return expanded


def search_topics_data(  # noqa: PLR0913
    topics: list[Topic],
    query: str,
    *,
    profile: str = "all",
    limit: int = 8,
    expand_hops: int = 5,
    db_path: Path | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    if not topics:
        return {"query": query, "direct": [], "expanded": []}

    topic_by_id = {t.id: t for t in topics}
    allowed_ids = {t.id for t in topics if profile == "all" or profile in t.profiles}

    direct_hits: list[tuple[str, float]] = []
    if conn is not None:
        direct_hits = fts_direct_hits_from_conn(conn, query, allowed_ids, topic_by_id, limit=limit)
    elif db_path is not None:
        direct_hits = _fts_direct_hits(db_path, query, allowed_ids, topic_by_id, limit=limit)

    if not direct_hits:
        uniq_tokens = list(dict.fromkeys(extract_query_tokens(query)))
        direct_hits = _fallback_substring_hits(topics, uniq_tokens, allowed_ids)

    direct_hits = direct_hits[:limit]
    expanded = _expand_via_ppr(
        direct_hits, topics, topic_by_id, allowed_ids, expand_hops=expand_hops
    )

    return {
        "query": query,
        "direct": [
            {
                "id": tid,
                "title": topic_by_id[tid].title,
                "domain": topic_by_id[tid].domain,
                "kind": topic_by_id[tid].kind,
                "score": round(score, 4),
                "summary_l0": topic_by_id[tid].summary_l0,
            }
            for tid, score in direct_hits
        ],
        "expanded": expanded,
    }


def search_kb(
    root: Path,
    query: str,
    profile: str = "all",
    limit: int = 8,
    expand_hops: int = 5,
) -> dict[str, Any]:
    topics = load_topics(root)
    if not topics:
        return {"query": query, "direct": [], "expanded": []}
    db_path = ensure_index(root, topics)
    return search_topics_data(
        topics,
        query,
        profile=profile,
        limit=limit,
        expand_hops=expand_hops,
        db_path=db_path,
    )


def trace_impact_data(topics: list[Topic], node_id: str, max_depth: int = 3) -> dict[str, Any]:
    topic_by_id = {t.id: t for t in topics}
    if node_id not in topic_by_id:
        raise KeyError(f"Topic '{node_id}' not found")

    outgoing, incoming, _ = build_adjacency(topics)
    visited = {node_id}
    queue: collections.deque[tuple[str, int]] = collections.deque([(node_id, 0)])
    impacts: list[dict[str, Any]] = []

    while queue:
        cur, depth = queue.popleft()
        if depth >= max_depth:
            continue
        step_edges: list[tuple[str, str, str, str]] = [
            (e.target, e.type, "outgoing", e.note)
            for e in outgoing[cur]
            if e.type in ("affects", "causes_symptom", "tradeoff_with")
        ]
        step_edges.extend(
            (e.source, f"inverse:{e.type}", "incoming", e.note)
            for e in incoming[cur]
            if e.type in ("depends_on", "constrained_by", "implemented_by")
        )

        step_edges.sort(key=lambda x: (x[0], x[1]))
        for nxt, etype, direction, note in step_edges:
            if nxt in visited:
                continue
            visited.add(nxt)
            impacts.append(
                {
                    "depth": depth + 1,
                    "from": cur,
                    "id": nxt,
                    "title": topic_by_id[nxt].title,
                    "domain": topic_by_id[nxt].domain,
                    "kind": topic_by_id[nxt].kind,
                    "relation": etype,
                    "direction": direction,
                    "note": note,
                }
            )
            queue.append((nxt, depth + 1))

    return {
        "root": node_id,
        "title": topic_by_id[node_id].title,
        "max_depth": max_depth,
        "impacted": impacts,
    }


def trace_impact(root: Path, node_id: str, max_depth: int = 3) -> dict[str, Any]:
    return trace_impact_data(load_topics(root), node_id, max_depth=max_depth)


def _path_neighbors(
    u: str,
    outgoing: dict[str, list[Edge]],
    incoming: dict[str, list[Edge]],
    *,
    causal_only: bool,
) -> list[tuple[str, dict[str, str]]]:
    neighbors: list[tuple[str, dict[str, str]]] = [
        (
            e.target,
            {
                "from": u,
                "to": e.target,
                "arrow": f"--[{e.type}]-->",
                "type": e.type,
                "note": e.note,
            },
        )
        for e in sorted(outgoing[u], key=lambda x: (x.target, x.type))
        if not (causal_only and e.type in ("depends_on", "constrained_by"))
    ]
    neighbors.extend(
        (
            e.source,
            {
                "from": u,
                "to": e.source,
                "arrow": f"<--[{e.type}]--",
                "type": e.type,
                "note": e.note,
            },
        )
        for e in sorted(incoming[u], key=lambda x: (x.source, x.type))
        if not (causal_only and e.type not in ("depends_on", "constrained_by"))
    )
    return neighbors


def _bfs_path(
    src: str,
    dst: str,
    outgoing: dict[str, list[Edge]],
    incoming: dict[str, list[Edge]],
    *,
    causal_only: bool,
) -> list[dict[str, str]] | None:
    visited = {src}
    parent: dict[str, tuple[str, dict[str, str]]] = {}
    q: collections.deque[str] = collections.deque([src])
    while q:
        u = q.popleft()
        for v, step in _path_neighbors(u, outgoing, incoming, causal_only=causal_only):
            if v in visited:
                continue
            visited.add(v)
            parent[v] = (u, step)
            if v == dst:
                chain: list[dict[str, str]] = []
                cur = dst
                while cur != src:
                    prev, st = parent[cur]
                    chain.append(st)
                    cur = prev
                chain.reverse()
                return chain
            q.append(v)
    return None


def find_path_data(topics: list[Topic], src: str, dst: str) -> dict[str, Any]:
    topic_by_id = {t.id: t for t in topics}
    for nid in (src, dst):
        if nid not in topic_by_id:
            raise KeyError(f"Topic '{nid}' not found")

    if src == dst:
        return {"from": src, "to": dst, "mode": "trivial", "steps": []}

    outgoing, incoming, _ = build_adjacency(topics)
    steps = _bfs_path(src, dst, outgoing, incoming, causal_only=True)
    mode = "directed"
    if steps is None:
        steps = _bfs_path(src, dst, outgoing, incoming, causal_only=False)
        mode = "undirected"
    return {
        "from": src,
        "to": dst,
        "mode": mode if steps is not None else "unreachable",
        "steps": steps or [],
    }


def find_path(root: Path, src: str, dst: str) -> dict[str, Any]:
    return find_path_data(load_topics(root), src, dst)


def _match_symptoms(
    query: str,
    topics: list[Topic],
    topic_by_id: dict[str, Topic],
) -> list[Topic]:
    if query in topic_by_id and topic_by_id[query].kind == "symptom":
        return [topic_by_id[query]]

    symptoms = [t for t in topics if t.kind == "symptom"]
    tokens = list(dict.fromkeys(extract_query_tokens(query.lower().strip())))
    scored: list[tuple[int, Topic]] = []
    for s in symptoms:
        head = " ".join([s.id.replace("_", " "), s.title, " ".join(s.keywords)]).lower()
        l1 = f"{s.summary_l0} {s.l1_body}".lower()
        full = s.full_body.lower()
        score = 0
        for tok in tokens:
            pat = rf"\b{re.escape(tok)}"
            if re.search(pat, head):
                score += 4
            elif re.search(pat, l1):
                score += 2
            elif re.search(pat, full):
                score += 1
        if score > 0:
            scored.append((score, s))
    scored.sort(key=lambda x: (-x[0], x[1].id))
    return [s for _, s in scored[:5]]


def diagnose_symptom_data(topics: list[Topic], query: str) -> dict[str, Any]:
    topic_by_id = {t.id: t for t in topics}
    outgoing, incoming, _ = build_adjacency(topics)
    matched_symptoms = _match_symptoms(query, topics, topic_by_id)

    results: list[dict[str, Any]] = []
    for sym in matched_symptoms:
        direct_causes: list[dict[str, Any]] = []
        for e in sorted(incoming[sym.id], key=lambda x: x.source):
            if e.type == "causes_symptom":
                cause_topic = topic_by_id[e.source]
                prereqs = [
                    {"id": pe.target, "note": pe.note}
                    for pe in outgoing[cause_topic.id]
                    if pe.type == "depends_on" and pe.target in topic_by_id
                ]
                direct_causes.append(
                    {
                        "id": cause_topic.id,
                        "title": cause_topic.title,
                        "domain": cause_topic.domain,
                        "mechanism": e.note,
                        "verify_first": prereqs,
                    }
                )
        results.append(
            {
                "symptom_id": sym.id,
                "title": sym.title,
                "summary_l0": sym.summary_l0,
                "causes": direct_causes,
            }
        )

    return {"query": query, "matches": results}


def diagnose_symptom(root: Path, query: str) -> dict[str, Any]:
    return diagnose_symptom_data(load_topics(root), query)


def render_topic_markdown(
    topics: list[Topic],
    sources: dict[str, dict[str, Any]],
    topic_id: str,
    level: str = "l1",
) -> str:
    if level not in ("l0", "l1", "l2"):
        raise ValueError(f"Invalid level '{level}'. Expected l0, l1, or l2.")
    topic_by_id = {t.id: t for t in topics}
    if topic_id not in topic_by_id:
        raise KeyError(f"Topic '{topic_id}' not found")
    t = topic_by_id[topic_id]
    if level == "l0":
        return f"`{t.id}` [{t.domain} / {t.kind}]: {t.summary_l0}"

    outgoing, incoming, _ = build_adjacency(topics)
    out: list[str] = [
        f"# {t.title} (`{t.id}`)",
        (
            f"Domain: `{t.domain}` | Kind: `{t.kind}` | Profiles: `{', '.join(t.profiles)}`"
            f" | Updated: `{t.updated}`"
        ),
        f"ECU Families: `{', '.join(t.ecu_families)}`",
        "",
        t.l1_body if level == "l1" else t.full_body,
    ]
    if outgoing[t.id] or incoming[t.id]:
        out.append("\n## Graph Relations")
        out.extend(f"- `--[{e.type}]-->` `{e.target}`: {e.note}" for e in outgoing[t.id])
        out.extend(f"- `<--[{e.type}]--` `{e.source}`: {e.note}" for e in incoming[t.id])
    if t.citations:
        out.append("\n## Pinpoint Citations")
        out.extend(f"- `{cit.source}` ({cit.section}): {cit.fact}" for cit in t.citations)
    out.append("\n## Sources")
    for sid in t.sources:
        src = sources.get(sid)
        if src is not None:
            out.append(f"- `{sid}` ({src['access']}): {src['title']} -- {src['url']}")
        else:
            out.append(f"- `{sid}`")
    return "\n".join(out)


def render_domains_list(
    domains: list[dict[str, Any]],
    topics: list[Topic],
    profile: str = "all",
) -> str:
    by_dom: dict[str, list[Topic]] = {}
    for t in topics:
        if profile == "all" or profile in t.profiles:
            by_dom.setdefault(t.domain, []).append(t)
    lines: list[str] = []
    for dom in domains:
        if profile != "all" and profile not in dom["profiles"]:
            continue
        d_id = dom["id"]
        d_topics = sorted(by_dom.get(d_id, []), key=lambda x: x.id)
        lines.append(f"{d_id} ({len(d_topics)} topics) -- {dom['title']}")
        lines.extend(f"  - {t.id} [{t.kind}]: {t.title}" for t in d_topics)
    return "\n".join(lines)
