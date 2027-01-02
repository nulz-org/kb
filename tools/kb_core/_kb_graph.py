"""Pure-stdlib graph analytics, artifact compiler, FTS5 indexer, and bootstrap assembler."""

from __future__ import annotations

import collections
import contextlib
import json
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ._kb_model import (
    CORE_BOOTSTRAP_FILES,
    EDGE_PPR_WEIGHTS,
    VALID_PROFILE_SET,
    VALID_PROFILES,
    Edge,
    Topic,
    load_domains,
    load_topics,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

MIN_BETWEENNESS_NODES = 3
MAX_COMMUNITY_DISPLAY = 10


def build_adjacency(
    topics: list[Topic],
) -> tuple[
    dict[str, list[Edge]],
    dict[str, list[Edge]],
    dict[str, dict[str, float]],
]:
    node_ids = [t.id for t in topics]
    outgoing: dict[str, list[Edge]] = {nid: [] for nid in node_ids}
    incoming: dict[str, list[Edge]] = {nid: [] for nid in node_ids}
    undirected: dict[str, dict[str, float]] = {nid: {} for nid in node_ids}

    id_set = set(node_ids)
    for topic in topics:
        for edge in topic.edges:
            if edge.target not in id_set:
                continue
            outgoing[edge.source].append(edge)
            incoming[edge.target].append(edge)
            w = EDGE_PPR_WEIGHTS.get(edge.type, 0.5)
            undirected[edge.source][edge.target] = max(
                undirected[edge.source].get(edge.target, 0.0), w
            )
            undirected[edge.target][edge.source] = max(
                undirected[edge.target].get(edge.source, 0.0), w
            )
    return outgoing, incoming, undirected


def compute_pagerank(
    undirected: dict[str, dict[str, float]],
    damping: float = 0.85,
    iterations: int = 50,
    personalization: dict[str, float] | None = None,
) -> dict[str, float]:
    nodes = sorted(undirected.keys())
    n = len(nodes)
    if n == 0:
        return {}
    if personalization is not None and personalization:
        total_p = sum(max(0.0, personalization.get(u, 0.0)) for u in nodes)
        if total_p <= 0.0:
            pers = dict.fromkeys(nodes, 1.0 / n)
        else:
            pers = {u: max(0.0, personalization.get(u, 0.0)) / total_p for u in nodes}
    else:
        pers = dict.fromkeys(nodes, 1.0 / n)

    rank = dict(pers)
    weighted_deg = {u: sum(undirected[u].values()) for u in nodes}

    for _ in range(iterations):
        new_rank = {u: (1.0 - damping) * pers[u] for u in nodes}
        dangling_mass = sum(rank[u] for u in nodes if weighted_deg[u] == 0.0)
        if dangling_mass > 0.0:
            for u in nodes:
                new_rank[u] += damping * dangling_mass * pers[u]
        for u in nodes:
            deg = weighted_deg[u]
            if deg == 0.0:
                continue
            share = damping * rank[u] / deg
            for v, w in undirected[u].items():
                new_rank[v] += share * w
        rank = new_rank

    return {u: round(rank[u], 6) for u in nodes}


def _brandes_single_source(
    source: str,
    nodes: list[str],
    undirected: dict[str, dict[str, float]],
    cb: dict[str, float],
) -> None:
    stack: list[str] = []
    pred: dict[str, list[str]] = {w: [] for w in nodes}
    sigma = dict.fromkeys(nodes, 0.0)
    dist = dict.fromkeys(nodes, -1)
    sigma[source] = 1.0
    dist[source] = 0
    queue: collections.deque[str] = collections.deque([source])

    while queue:
        v = queue.popleft()
        stack.append(v)
        for w in sorted(undirected[v].keys()):
            if dist[w] < 0:
                queue.append(w)
                dist[w] = dist[v] + 1
            if dist[w] == dist[v] + 1:
                sigma[w] += sigma[v]
                pred[w].append(v)

    delta = dict.fromkeys(nodes, 0.0)
    while stack:
        w = stack.pop()
        for v in pred[w]:
            if sigma[w] > 0:
                delta[v] += (sigma[v] / sigma[w]) * (1.0 + delta[w])
        if w != source:
            cb[w] += delta[w]


def compute_betweenness(undirected: dict[str, dict[str, float]]) -> dict[str, float]:
    """Brandes algorithm for unweighted undirected betweenness centrality."""
    nodes = sorted(undirected.keys())
    n = len(nodes)
    cb = dict.fromkeys(nodes, 0.0)
    if n < MIN_BETWEENNESS_NODES:
        return cb

    for s in nodes:
        _brandes_single_source(s, nodes, undirected, cb)

    scale = 1.0 / ((n - 1) * (n - 2))
    return {v: round((cb[v] / 2.0) * scale * 2.0, 6) for v in nodes}


@dataclass
class _LouvainState:
    nodes: list[str]
    undirected: dict[str, dict[str, float]]
    k: dict[str, float]
    two_m: float
    comm: dict[str, int]
    comm_tot: dict[int, float]


def _louvain_pass(state: _LouvainState) -> bool:
    moved = False
    for u in state.nodes:
        if state.k[u] == 0.0:
            continue
        cur_c = state.comm[u]
        state.comm_tot[cur_c] -= state.k[u]

        neighbor_weights: dict[int, float] = collections.defaultdict(float)
        for v, w in state.undirected[u].items():
            neighbor_weights[state.comm[v]] += w

        best_c = cur_c
        best_gain = 0.0
        for cand_c in sorted(neighbor_weights.keys()):
            k_i_in = neighbor_weights[cand_c]
            gain = k_i_in - (state.k[u] * state.comm_tot[cand_c]) / state.two_m
            if gain > best_gain + 1e-12:
                best_gain = gain
                best_c = cand_c

        state.comm[u] = best_c
        state.comm_tot[best_c] += state.k[u]
        if best_c != cur_c:
            moved = True
    return moved


def detect_communities(undirected: dict[str, dict[str, float]]) -> list[list[str]]:
    """Deterministic greedy modularity optimization (single-level Louvain pass)."""
    nodes = sorted(undirected.keys())
    if not nodes:
        return []

    k = {u: sum(undirected[u].values()) for u in nodes}
    two_m = sum(k.values())
    if two_m == 0.0:
        return [[u] for u in nodes]

    state = _LouvainState(
        nodes=nodes,
        undirected=undirected,
        k=k,
        two_m=two_m,
        comm={u: idx for idx, u in enumerate(nodes)},
        comm_tot={idx: k[u] for idx, u in enumerate(nodes)},
    )

    for _ in range(25):
        if not _louvain_pass(state):
            break

    groups: dict[int, list[str]] = collections.defaultdict(list)
    for u in nodes:
        groups[state.comm[u]].append(u)
    result = [sorted(members) for members in groups.values()]
    result.sort(key=lambda m: (-len(m), m[0]))
    return result


def topological_depends_on(topics: list[Topic]) -> tuple[list[str], list[str]]:
    """Return (ordered_ids, cycle_nodes) where B precedes A whenever A depends_on B."""
    node_ids = sorted(t.id for t in topics)
    id_set = set(node_ids)
    # Prerequisite edge: prereq -> dependent
    adj: dict[str, list[str]] = {u: [] for u in node_ids}
    indeg = dict.fromkeys(node_ids, 0)

    for topic in topics:
        seen_prereqs: set[str] = set()
        for edge in topic.edges:
            if (
                edge.type == "depends_on"
                and edge.target in id_set
                and edge.target not in seen_prereqs
            ):
                seen_prereqs.add(edge.target)
                adj[edge.target].append(topic.id)
                indeg[topic.id] += 1

    for neighbors in adj.values():
        neighbors.sort()

    ready = sorted(u for u in node_ids if indeg[u] == 0)
    order: list[str] = []
    while ready:
        u = ready.pop(0)
        order.append(u)
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                ready.append(v)
                ready.sort()

    if len(order) == len(node_ids):
        return order, []

    cycle_nodes = sorted(u for u in node_ids if indeg[u] > 0)
    return order, cycle_nodes


def _build_tree_domains(
    domains: list[dict[str, Any]],
    topics_by_domain: dict[str, list[Topic]],
) -> list[dict[str, Any]]:
    tree_domains: list[dict[str, Any]] = []
    for dom in domains:
        d_id = dom["id"]
        d_topics = sorted(topics_by_domain.get(d_id, []), key=lambda x: x.id)
        tree_domains.append(
            {
                "id": d_id,
                "title": dom["title"],
                "profiles": dom["profiles"],
                "summary": dom["summary"],
                "topic_count": len(d_topics),
                "topics": [
                    {
                        "id": t.id,
                        "title": t.title,
                        "kind": t.kind,
                        "profiles": t.profiles,
                        "summary_l0": t.summary_l0,
                        "path": t.rel_path,
                        "sections": t.headings,
                    }
                    for t in d_topics
                ],
            }
        )
    return tree_domains


def compile_graph_data(
    domains: list[dict[str, Any]],
    topics: list[Topic],
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    topic_by_id = {t.id: t for t in topics}
    outgoing, incoming, undirected = build_adjacency(topics)
    pr = compute_pagerank(undirected)
    btw = compute_betweenness(undirected)
    communities = detect_communities(undirected)
    topo_order, cycle_nodes = topological_depends_on(topics)

    node_community: dict[str, int] = {}
    for c_idx, members in enumerate(communities, start=1):
        for m in members:
            node_community[m] = c_idx

    sorted_topics = sorted(topics, key=lambda x: x.id)
    nodes_json: list[dict[str, Any]] = [
        {
            "id": t.id,
            "title": t.title,
            "domain": t.domain,
            "kind": t.kind,
            "profiles": t.profiles,
            "ecu_families": t.ecu_families,
            "keywords": t.keywords,
            "sources": t.sources,
            "updated": t.updated,
            "summary_l0": t.summary_l0,
            "path": t.rel_path,
            "in_degree": len(incoming[t.id]),
            "out_degree": len(outgoing[t.id]),
            "pagerank": pr.get(t.id, 0.0),
            "betweenness": btw.get(t.id, 0.0),
            "community": node_community.get(t.id, 0),
        }
        for t in sorted_topics
    ]

    edges_json = [
        {
            "source": e.source,
            "target": e.target,
            "type": e.type,
            "note": e.note,
        }
        for t in sorted_topics
        for e in t.edges
        if e.target in topic_by_id
    ]

    cross_domain_bridges: list[dict[str, Any]] = []
    for t in sorted(topics, key=lambda x: (-btw.get(x.id, 0.0), -pr.get(x.id, 0.0), x.id)):
        neighbor_domains = {topic_by_id[nb].domain for nb in undirected[t.id] if nb in topic_by_id}
        neighbor_domains.discard(t.domain)
        if neighbor_domains:
            cross_domain_bridges.append(
                {
                    "id": t.id,
                    "domain": t.domain,
                    "connected_domains": sorted(neighbor_domains),
                    "betweenness": btw.get(t.id, 0.0),
                    "pagerank": pr.get(t.id, 0.0),
                }
            )

    god_nodes = sorted(
        nodes_json,
        key=lambda n: (-n["pagerank"], -(n["in_degree"] + n["out_degree"]), n["id"]),
    )[:12]

    communities_json = [
        {
            "id": idx,
            "size": len(members),
            "primary_domains": [
                d
                for d, _ in collections.Counter(topic_by_id[m].domain for m in members).most_common(
                    3
                )
            ],
            "members": members,
        }
        for idx, members in enumerate(communities, start=1)
    ]

    graph_obj: dict[str, Any] = {
        "schema_version": 1,
        "stats": {
            "domains": len(domains),
            "topics": len(topics),
            "edges": len(edges_json),
            "communities": len(communities_json),
            "depends_on_acyclic": len(cycle_nodes) == 0,
        },
        "god_nodes": [n["id"] for n in god_nodes],
        "topological_calibration_order": topo_order,
        "cycle_nodes": cycle_nodes,
        "communities": communities_json,
        "cross_domain_bridges": cross_domain_bridges[:15],
        "nodes": nodes_json,
        "edges": edges_json,
    }

    topics_by_domain: dict[str, list[Topic]] = collections.defaultdict(list)
    for t in topics:
        topics_by_domain[t.domain].append(t)

    tree_obj: dict[str, Any] = {
        "schema_version": 1,
        "domains": _build_tree_domains(domains, topics_by_domain),
    }

    report_md = render_graph_report(domains, topics, graph_obj, topics_by_domain)
    return graph_obj, report_md, tree_obj


def _append_report_hubs(lines: list[str], graph_obj: dict[str, Any]) -> None:
    lines.extend(["", "## God Nodes (Central Hubs)"])
    if not graph_obj["god_nodes"]:
        lines.append("- None yet (populate `topics/` and run `python3 tools/kb.py build`).")
        return
    node_map = {n["id"]: n for n in graph_obj["nodes"]}
    lines.append("| Topic ID | Domain | Kind | Degree (in/out) | PageRank | Summary |")
    lines.append("|---|---|---|---|---|---|")
    lines.extend(
        f"| `{nid}` | `{node_map[nid]['domain']}` | `{node_map[nid]['kind']}` | "
        f"{node_map[nid]['in_degree']}/{node_map[nid]['out_degree']} | "
        f"{node_map[nid]['pagerank']:.4f} | {node_map[nid]['summary_l0']} |"
        for nid in graph_obj["god_nodes"]
    )


def _append_report_bridges_and_comms(lines: list[str], graph_obj: dict[str, Any]) -> None:
    lines.extend(["", "## Cross-Domain Bridges"])
    bridges = graph_obj["cross_domain_bridges"]
    if not bridges:
        lines.append("- No cross-domain edges compiled yet.")
    else:
        for b in bridges[:10]:
            connected = ", ".join(f"`{d}`" for d in b["connected_domains"])
            lines.append(
                f"- `{b['id']}` (`{b['domain']}`) -> bridges to {connected} "
                f"(betweenness={b['betweenness']:.4f})"
            )

    lines.extend(["", "## Communities"])
    comms = graph_obj["communities"]
    if not comms:
        lines.append("- No topic communities compiled yet.")
        return
    for c in comms:
        doms = ", ".join(f"`{d}`" for d in c["primary_domains"])
        members = ", ".join(f"`{m}`" for m in c["members"][:MAX_COMMUNITY_DISPLAY])
        extra = len(c["members"]) - MAX_COMMUNITY_DISPLAY
        suffix = f" (+{extra} more)" if extra > 0 else ""
        lines.append(
            f"- **Community {c['id']}** (size {c['size']}, domains: {doms}): {members}{suffix}"
        )


def render_graph_report(
    domains: list[dict[str, Any]],
    topics: list[Topic],
    graph_obj: dict[str, Any],
    topics_by_domain: dict[str, list[Topic]],
) -> str:
    topic_by_id = {t.id: t for t in topics}
    stats = graph_obj["stats"]
    dag_state = "yes" if stats["depends_on_acyclic"] else "NO (cycle detected)"
    lines: list[str] = [
        "# Knowledge Graph Report",
        "",
        "Generated deterministically by `python3 tools/kb.py build`. Do not edit by hand.",
        "",
        "## Overview",
        f"- Domains: {stats['domains']}",
        f"- Topics: {stats['topics']}",
        f"- Typed edges: {stats['edges']}",
        f"- Detected communities: {stats['communities']}",
        f"- `depends_on` DAG valid: {dag_state}",
        "",
        "## Domain Coverage",
        "| Domain | Profiles | Topics | Summary |",
        "|---|---|---|---|",
    ]
    for dom in domains:
        d_id = dom["id"]
        count = len(topics_by_domain.get(d_id, []))
        profs = ", ".join(dom["profiles"])
        lines.append(f"| `{d_id}` | {profs} | {count} | {dom['summary']} |")

    _append_report_hubs(lines, graph_obj)
    _append_report_bridges_and_comms(lines, graph_obj)

    lines.extend(["", "## Topological Calibration Order (`depends_on` DAG)"])
    topo = [nid for nid in graph_obj["topological_calibration_order"] if nid in topic_by_id]
    dep_participants: set[str] = set()
    for e in graph_obj["edges"]:
        if e["type"] == "depends_on":
            dep_participants.add(e["source"])
            dep_participants.add(e["target"])
    ordered_deps = [nid for nid in topo if nid in dep_participants]
    if not ordered_deps:
        lines.append("- No `depends_on` chains compiled yet.")
    else:
        lines.extend(
            f"{idx}. `{nid}` -- {topic_by_id[nid].title}"
            for idx, nid in enumerate(ordered_deps, start=1)
        )

    lines.append("")
    return "\n".join(lines)


def populate_fts5_index(conn: sqlite3.Connection, topics: Sequence[Topic]) -> None:
    """Create and populate the FTS5 ``topics_fts`` virtual table on ``conn``."""
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute(
        """
        CREATE VIRTUAL TABLE topics_fts USING fts5(
            id,
            title,
            domain,
            kind,
            profiles,
            ecu_families,
            keywords,
            summary_l0,
            l1_body,
            full_body,
            tokenize = 'porter unicode61'
        )
        """
    )
    for t in sorted(topics, key=lambda x: x.id):
        conn.execute(
            "INSERT INTO topics_fts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                t.id,
                t.title,
                t.domain,
                t.kind,
                " ".join(t.profiles),
                " ".join(t.ecu_families),
                " ".join(t.keywords),
                t.summary_l0,
                t.l1_body,
                t.full_body,
            ),
        )
    conn.commit()


def build_sqlite_index_bytes(topics: Sequence[Topic]) -> bytes:
    """Build a deterministic read-only-safe SQLite FTS5 index image in memory."""
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        populate_fts5_index(conn, topics)
        serialize_fn = getattr(conn, "serialize", None)
        if callable(serialize_fn):
            raw = serialize_fn()
            if isinstance(raw, (bytes, bytearray)):
                return bytes(raw)
    with tempfile.TemporaryDirectory(prefix="kb_fts_build_") as td:
        tmp_db = build_sqlite_index(Path(td), list(topics))
        return tmp_db.read_bytes()


def build_sqlite_index(root: Path, topics: list[Topic]) -> Path:
    build_dir = root / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    db_path = build_dir / "index.sqlite"
    if db_path.exists():
        db_path.unlink()

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        populate_fts5_index(conn, topics)
    return db_path


def write_compiled_artifacts(root: Path) -> dict[str, Any]:
    domains = load_domains(root)
    topics = load_topics(root)
    graph_obj, report_md, tree_obj = compile_graph_data(domains, topics)

    build_dir = root / "build"
    build_dir.mkdir(parents=True, exist_ok=True)

    (build_dir / "graph.json").write_text(
        json.dumps(graph_obj, indent=2, ensure_ascii=True) + "\n", encoding="utf-8"
    )
    (build_dir / "GRAPH_REPORT.md").write_text(report_md, encoding="utf-8")
    (build_dir / "tree.json").write_text(
        json.dumps(tree_obj, indent=2, ensure_ascii=True) + "\n", encoding="utf-8"
    )
    build_sqlite_index(root, topics)
    return graph_obj


def _bootstrap_routing_header(routing_mode: Literal["cli", "mcp"]) -> tuple[str, list[str]]:
    if routing_mode == "mcp":
        intro = (
            "Use the read-only `engine-calibration-kb` MCP tools (`search_topics`, `get_topic`, "
            "`diagnose_symptom`, `trace_impact`, `find_causal_path`, `list_domains`, `calculate`) "
            "to query deeper L1/L2 knowledge on demand."
        )
        commands = [
            "## Routing Map & MCP Quick Tools",
            (
                "- `engine_calibration_kb_search_topics(query, profile)`"
                " -- FTS5 + graph PPR multi-hop search"
            ),
            (
                "- `engine_calibration_kb_get_topic(topic_id, level='l1'|'l2')`"
                " -- inspect topic invariants (L1) or full card (L2)"
            ),
            (
                "- `engine_calibration_kb_trace_impact(topic_id, depth)`"
                " -- trace physical & calibration blast radius"
            ),
            (
                "- `engine_calibration_kb_find_causal_path(from_id, to_id)`"
                " -- trace causal chain between two topics"
            ),
            (
                "- `engine_calibration_kb_diagnose_symptom(symptom)`"
                " -- reverse-trace root causes for log/drivability issues"
            ),
            (
                "- `engine_calibration_kb_calculate(calculator, params)`"
                " -- run verified physics calculators (`list` for schemas)"
            ),
        ]
        return intro, commands

    intro = (
        "Use `python3 tools/kb.py search|show|impact|path|diagnose`"
        " to query deeper L1/L2 knowledge on demand."
    )
    commands = [
        "## Routing Map & CLI Quick Commands",
        '- `python3 tools/kb.py search "<query>"` -- FTS5 + graph PPR multi-hop search',
        (
            "- `python3 tools/kb.py show <id> --level l1|l2`"
            " -- inspect topic invariants (L1) or full card (L2)"
        ),
        "- `python3 tools/kb.py impact <id>` -- trace physical & calibration blast radius",
        "- `python3 tools/kb.py path <from_id> <to_id>` -- trace causal chain between two topics",
        (
            '- `python3 tools/kb.py diagnose "<symptom>"`'
            " -- reverse-trace root causes for log/drivability issues"
        ),
    ]
    return intro, commands


def assemble_bootstrap_from_data(  # noqa: PLR0913
    profile: str,
    *,
    core_texts: Mapping[str, str],
    profile_texts: Mapping[str, str],
    domains: list[dict[str, Any]],
    topics: list[Topic],
    routing_mode: Literal["cli", "mcp"] = "cli",
) -> str:
    if profile != "all" and profile not in VALID_PROFILE_SET:
        raise ValueError(f"Unknown profile '{profile}'. Valid: all, {', '.join(VALID_PROFILES)}")

    intro, routing_cmds = _bootstrap_routing_header(routing_mode)
    parts: list[str] = [
        f"# Engine Calibration KB Bootstrap (profile: {profile})",
        "",
        intro,
    ]

    for fname in CORE_BOOTSTRAP_FILES:
        text = core_texts.get(fname)
        if text is not None:
            parts.extend(["", "---", "", text.strip()])

    selected_profiles = list(VALID_PROFILES) if profile == "all" else [profile]
    for prof in selected_profiles:
        text = profile_texts.get(prof)
        if text is not None:
            parts.extend(["", "---", "", text.strip()])

    filtered_domains = [d for d in domains if profile == "all" or profile in d.get("profiles", [])]
    filtered_topics = [t for t in topics if profile == "all" or profile in t.profiles]
    topics_by_domain: dict[str, list[Topic]] = collections.defaultdict(list)
    for t in filtered_topics:
        topics_by_domain[t.domain].append(t)

    routing_lines = [
        "",
        "---",
        "",
        *routing_cmds,
        "",
        "| Domain | Topics | Scope |",
        "|---|---|---|",
    ]
    for dom in filtered_domains:
        d_id = dom["id"]
        count = len(topics_by_domain.get(d_id, []))
        routing_lines.append(f"| `{d_id}` | {count} | {dom['summary']} |")

    if filtered_topics:
        _, _, undirected = build_adjacency(filtered_topics)
        pr = compute_pagerank(undirected)
        top_hubs = sorted(filtered_topics, key=lambda t: (-pr.get(t.id, 0.0), t.id))[:8]
        routing_lines.extend(["", "### Top Graph Hubs (God Nodes)"])
        routing_lines.extend(f"- `{hub.id}` (`{hub.domain}`): {hub.summary_l0}" for hub in top_hubs)

    parts.extend(routing_lines)
    parts.append("")
    return "\n".join(parts)


def assemble_bootstrap(root: Path, profile: str) -> str:
    boot_dir = root / "bootstrap"
    core_texts: dict[str, str] = {}
    for fname in CORE_BOOTSTRAP_FILES:
        fpath = boot_dir / fname
        if fpath.exists():
            core_texts[fname] = fpath.read_text(encoding="utf-8")

    profile_texts: dict[str, str] = {}
    for prof in VALID_PROFILES:
        pfile = boot_dir / "profiles" / f"{prof}.md"
        if pfile.exists():
            profile_texts[prof] = pfile.read_text(encoding="utf-8")

    return assemble_bootstrap_from_data(
        profile,
        core_texts=core_texts,
        profile_texts=profile_texts,
        domains=load_domains(root),
        topics=load_topics(root),
    )
