"""Schema, graph, ASCII/sign-gate, budget, freshness, and regression benchmark validation."""

from __future__ import annotations

import collections
import json
import re
import tomllib
from typing import TYPE_CHECKING, Any

from _kb_graph import assemble_bootstrap, compile_graph_data, topological_depends_on
from _kb_model import (
    BOOTSTRAP_ALL_BUDGET_BYTES,
    BOOTSTRAP_SINGLE_BUDGET_BYTES,
    CORE_BOOTSTRAP_FILES,
    DOUBLE_NEGATIVE_ATDC_RE,
    SUMMARY_L0_MAX_CHARS,
    VALID_ECU_FAMILIES,
    VALID_EDGE_TYPES,
    VALID_KINDS,
    VALID_PROFILE_SET,
    VALID_PROFILES,
    Topic,
    load_domains,
    load_sources,
    parse_topic_file,
)
from _kb_query import diagnose_symptom, find_path, search_kb, trace_impact

if TYPE_CHECKING:
    from pathlib import Path

MAX_ASCII_ORD = 127


def _validate_topic_citations(t: Topic, source_ids: set[str]) -> list[str]:
    errors: list[str] = []
    for cit in t.citations:
        if cit.source not in source_ids:
            errors.append(f"{t.rel_path}: citation references unknown source '{cit.source}'")
        elif cit.source not in t.sources:
            errors.append(
                f"{t.rel_path}: citation source '{cit.source}' is missing from topic sources list"
            )
        if not cit.section or not cit.fact:
            errors.append(
                f"{t.rel_path}: citation for '{cit.source}' must include section and fact"
            )
    return errors


def _validate_topic_provenance(t: Topic, source_ids: set[str]) -> list[str]:
    errors: list[str] = []
    if not t.keywords:
        errors.append(f"{t.rel_path}: keywords must be non-empty")
    if not t.sources:
        errors.append(f"{t.rel_path}: sources must be non-empty")
    else:
        errors.extend(
            f"{t.rel_path}: unknown source id '{sid}'" for sid in t.sources if sid not in source_ids
        )
    errors.extend(_validate_topic_citations(t, source_ids))
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", t.updated):
        errors.append(f"{t.rel_path}: updated must be YYYY-MM-DD (got '{t.updated}')")
    if not t.summary_l0:
        errors.append(f"{t.rel_path}: missing summary_l0")
    elif len(t.summary_l0) > SUMMARY_L0_MAX_CHARS:
        errors.append(
            f"{t.rel_path}: summary_l0 exceeds {SUMMARY_L0_MAX_CHARS} chars ({len(t.summary_l0)})"
        )
    if not t.l1_body:
        errors.append(f"{t.rel_path}: missing '## L1: ...' section")
    return errors


def _validate_topic_metadata(
    t: Topic,
    expected_parent: str,
    domain_ids: set[str],
    source_ids: set[str],
) -> list[str]:
    errors: list[str] = []
    if not t.title:
        errors.append(f"{t.rel_path}: missing title")
    if t.domain not in domain_ids:
        errors.append(f"{t.rel_path}: unknown domain '{t.domain}'")
    if t.domain != expected_parent:
        errors.append(
            f"{t.rel_path}: domain '{t.domain}' does not match parent directory '{expected_parent}'"
        )
    if t.kind not in VALID_KINDS:
        errors.append(f"{t.rel_path}: invalid kind '{t.kind}'")
    if not t.profiles or any(p not in VALID_PROFILE_SET for p in t.profiles):
        errors.append(f"{t.rel_path}: invalid profiles {t.profiles}")
    if not t.ecu_families or any(f not in VALID_ECU_FAMILIES for f in t.ecu_families):
        errors.append(f"{t.rel_path}: invalid or empty ecu_families {t.ecu_families}")
    errors.extend(_validate_topic_provenance(t, source_ids))
    return errors


def _load_and_validate_topics(
    root: Path,
    domain_ids: set[str],
    source_ids: set[str],
) -> tuple[list[Topic], dict[str, str], list[str]]:
    topics: list[Topic] = []
    seen_ids: dict[str, str] = {}
    errors: list[str] = []
    topics_dir = root / "topics"
    if not topics_dir.exists():
        return topics, seen_ids, errors

    for path in sorted(p for p in topics_dir.rglob("*.md") if p.is_file()):
        rel_path = path.relative_to(root).as_posix()
        try:
            t = parse_topic_file(path, root)
        except (OSError, TypeError, ValueError) as exc:
            errors.append(str(exc))
            continue
        topics.append(t)

        if not t.id or not re.fullmatch(r"[a-z0-9_]+", t.id):
            errors.append(f"{rel_path}: invalid or missing snake_case id '{t.id}'")
        elif t.id in seen_ids:
            errors.append(f"{rel_path}: duplicate id '{t.id}' (already in {seen_ids[t.id]})")
        else:
            seen_ids[t.id] = rel_path

        errors.extend(_validate_topic_metadata(t, path.parent.name, domain_ids, source_ids))
    return topics, seen_ids, errors


def _validate_markdown_hygiene(root: Path) -> list[str]:
    errors: list[str] = []
    for scan_dir in (root / "bootstrap", root / "topics"):
        if not scan_dir.exists():
            continue
        for md_path in sorted(p for p in scan_dir.rglob("*.md") if p.is_file()):
            rel_p = md_path.relative_to(root).as_posix()
            raw_txt = md_path.read_text(encoding="utf-8")
            for lineno, line in enumerate(raw_txt.splitlines(), start=1):
                if any(ord(ch) > MAX_ASCII_ORD for ch in line):
                    errors.append(f"{rel_p}:{lineno}: non-ASCII character detected")
                    break
            m_sign = DOUBLE_NEGATIVE_ATDC_RE.search(raw_txt)
            if m_sign:
                errors.append(
                    f"{rel_p}: double-negative ATDC angle '{m_sign.group(0)}' "
                    "(use positive deg ATDC or negative deg BTDC)"
                )
    return errors


def _validate_topic_edges(
    t: Topic,
    id_set: set[str],
    seen_edge_keys: set[tuple[str, str, str]],
    incoming_by_type: dict[str, set[str]],
) -> list[str]:
    errors: list[str] = []
    for e in t.edges:
        if e.type not in VALID_EDGE_TYPES:
            errors.append(f"{t.rel_path}: invalid edge type '{e.type}'")
        if not e.target or e.target not in id_set:
            errors.append(f"{t.rel_path}: dangling edge target '{e.target}'")
        if e.target == t.id:
            errors.append(f"{t.rel_path}: self-loop edge on '{t.id}'")
        if not e.note:
            errors.append(f"{t.rel_path}: edge to '{e.target}' missing note")
        ekey = (t.id, e.target, e.type)
        if ekey in seen_edge_keys:
            errors.append(f"{t.rel_path}: duplicate edge {t.id} --[{e.type}]--> {e.target}")
        seen_edge_keys.add(ekey)
        if e.target in id_set:
            incoming_by_type[e.target].add(e.type)
    return errors


def _validate_edges_and_dag(topics: list[Topic], id_set: set[str]) -> list[str]:
    errors: list[str] = []
    seen_edge_keys: set[tuple[str, str, str]] = set()
    incoming_by_type: dict[str, set[str]] = collections.defaultdict(set)
    for t in topics:
        errors.extend(_validate_topic_edges(t, id_set, seen_edge_keys, incoming_by_type))

    for t in topics:
        if t.kind == "symptom" and "causes_symptom" not in incoming_by_type[t.id]:
            errors.append(f"{t.rel_path}: symptom '{t.id}' has no incoming 'causes_symptom' edges")
        if t.kind == "platform" and "implemented_by" not in incoming_by_type[t.id]:
            errors.append(f"{t.rel_path}: platform '{t.id}' has no incoming 'implemented_by' edges")

    _, cycle_nodes = topological_depends_on(topics)
    if cycle_nodes:
        errors.append(f"depends_on cycle detected involving: {', '.join(cycle_nodes)}")
    return errors


def _validate_bootstrap_budgets(root: Path) -> list[str]:
    errors: list[str] = []
    boot_dir = root / "bootstrap"
    errors.extend(
        f"Missing core bootstrap file: bootstrap/{fname}"
        for fname in CORE_BOOTSTRAP_FILES
        if not (boot_dir / fname).exists()
    )
    errors.extend(
        f"Missing profile bootstrap file: bootstrap/profiles/{prof}.md"
        for prof in VALID_PROFILES
        if not (boot_dir / "profiles" / f"{prof}.md").exists()
    )
    for prof in ("all", *VALID_PROFILES):
        try:
            text = assemble_bootstrap(root, prof)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            errors.append(f"Bootstrap profile '{prof}' failed: {exc}")
            continue
        size = len(text.encode("utf-8"))
        budget = BOOTSTRAP_ALL_BUDGET_BYTES if prof == "all" else BOOTSTRAP_SINGLE_BUDGET_BYTES
        if size > budget:
            errors.append(
                f"Bootstrap profile '{prof}' exceeds budget: {size} bytes > {budget} bytes"
            )
    return errors


def _validate_fresh_build(
    root: Path,
    domains: list[dict[str, Any]],
    topics: list[Topic],
) -> list[str]:
    errors: list[str] = []
    graph_obj, report_md, tree_obj = compile_graph_data(domains, topics)
    expected_files = {
        "graph.json": json.dumps(graph_obj, indent=2, ensure_ascii=True) + "\n",
        "GRAPH_REPORT.md": report_md,
        "tree.json": json.dumps(tree_obj, indent=2, ensure_ascii=True) + "\n",
    }
    build_dir = root / "build"
    for fname, expected in expected_files.items():
        fpath = build_dir / fname
        if not fpath.exists():
            errors.append(
                f"Missing compiled artifact: build/{fname} (run `python3 tools/kb.py build`)"
            )
        elif fpath.read_text(encoding="utf-8") != expected:
            errors.append(
                f"Stale compiled artifact: build/{fname} (run `python3 tools/kb.py build`)"
            )
    return errors


def check_kb(root: Path, require_fresh_build: bool = True) -> list[str]:  # noqa: FBT001, FBT002
    try:
        domains = load_domains(root)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        return [f"domains.toml: {exc}"]

    try:
        sources = load_sources(root)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        return [f"sources.toml: {exc}"]

    try:
        domain_ids = {d["id"] for d in domains}
    except (KeyError, TypeError) as exc:
        return [f"domains.toml: invalid domain entry: {exc}"]
    source_ids = set(sources.keys())

    topics, seen_ids, errors = _load_and_validate_topics(root, domain_ids, source_ids)
    errors.extend(_validate_markdown_hygiene(root))
    errors.extend(_validate_edges_and_dag(topics, set(seen_ids.keys())))
    errors.extend(_validate_bootstrap_budgets(root))

    if require_fresh_build and not errors:
        errors.extend(_validate_fresh_build(root, domains, topics))

    return errors


def _bench_search(
    root: Path,
    cases: list[dict[str, Any]],
) -> tuple[dict[str, int], list[str]]:
    failures: list[str] = []
    top1 = 0
    top3 = 0
    for case in cases:
        q = str(case["query"])
        prof = str(case.get("profile", "all"))
        expected = [str(x) for x in case["expect_top1"]]
        res = search_kb(root, q, profile=prof, limit=5, expand_hops=3)
        direct_ids = [d["id"] for d in res["direct"]]
        hit1 = bool(direct_ids and direct_ids[0] in expected)
        hit3 = any(eid in direct_ids[:3] for eid in expected)
        top1 += int(hit1)
        top3 += int(hit3)
        if not hit1:
            failures.append(
                f"[search] '{q}' (profile={prof}): expected top-1 in {expected},"
                f" got {direct_ids[:3]}"
            )
    return {"top1": top1, "top3": top3, "total": len(cases)}, failures


def _bench_diagnose(
    root: Path,
    cases: list[dict[str, Any]],
) -> tuple[dict[str, int], list[str]]:
    failures: list[str] = []
    passed = 0
    for case in cases:
        q = str(case["query"])
        exp_sym = str(case["expect_symptom"])
        exp_causes = [str(x) for x in case.get("expect_causes", [])]
        matches = diagnose_symptom(root, q)["matches"]
        if not matches or matches[0]["symptom_id"] != exp_sym:
            got_syms = [m["symptom_id"] for m in matches[:3]]
            failures.append(f"[diagnose] '{q}': expected '{exp_sym}', got {got_syms}")
            continue
        cause_ids = {c["id"] for c in matches[0]["causes"]}
        missing = [c for c in exp_causes if c not in cause_ids]
        if missing:
            failures.append(
                f"[diagnose] '{q}' ({exp_sym}): missing expected causes {missing}"
                f" (have {sorted(cause_ids)})"
            )
            continue
        passed += 1
    return {"passed": passed, "total": len(cases)}, failures


def _bench_impact(
    root: Path,
    cases: list[dict[str, Any]],
) -> tuple[dict[str, int], list[str]]:
    failures: list[str] = []
    passed = 0
    for case in cases:
        root_id = str(case["topic"])
        depth = int(case.get("depth", 3))
        expected = [str(x) for x in case["expect_impacted"]]
        res = trace_impact(root, root_id, max_depth=depth)
        got = {item["id"] for item in res["impacted"]}
        missing = [x for x in expected if x not in got]
        if missing:
            failures.append(f"[impact] '{root_id}' (depth={depth}): missing {missing}")
        else:
            passed += 1
    return {"passed": passed, "total": len(cases)}, failures


def _bench_path(
    root: Path,
    cases: list[dict[str, Any]],
) -> tuple[dict[str, int], list[str]]:
    failures: list[str] = []
    passed = 0
    for case in cases:
        src = str(case["from"])
        dst = str(case["to"])
        max_hops = int(case.get("max_hops", 6))
        res = find_path(root, src, dst)
        if res["mode"] == "unreachable" or len(res["steps"]) > max_hops:
            failures.append(
                f"[path] {src} -> {dst}: mode={res['mode']},"
                f" hops={len(res['steps'])} (max {max_hops})"
            )
        else:
            passed += 1
    return {"passed": passed, "total": len(cases)}, failures


def run_bench(root: Path, bench_path: Path | None = None) -> dict[str, Any]:
    path = bench_path or (root / "bench" / "queries.toml")
    if not path.exists():
        raise FileNotFoundError(f"Benchmark file not found: {path}")
    with path.open("rb") as f:
        spec = tomllib.load(f)

    search_res, f1 = _bench_search(root, spec.get("search", []))
    diag_res, f2 = _bench_diagnose(root, spec.get("diagnose", []))
    impact_res, f3 = _bench_impact(root, spec.get("impact", []))
    path_res, f4 = _bench_path(root, spec.get("path", []))
    failures = [*f1, *f2, *f3, *f4]

    return {
        "passed": len(failures) == 0,
        "search": search_res,
        "diagnose": diag_res,
        "impact": impact_res,
        "path": path_res,
        "failures": failures,
    }
