"""CLI subcommand handlers and output formatting for engine-calibration-kb."""

from __future__ import annotations

import collections
import http.client
import json
import subprocess
import sys
import time
import urllib.error
from typing import TYPE_CHECKING, Any

import calc as calc_mod
import refs as refs_mod
import telemetry as telemetry_mod
from _kb_graph import assemble_bootstrap, build_adjacency, write_compiled_artifacts
from _kb_model import Topic, load_domains, load_sources, load_topics
from _kb_query import diagnose_symptom, find_path, search_kb, trace_impact
from _kb_validate import check_kb, run_bench

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

MAX_COVERAGE_SOURCES_DISPLAY = 6


def cmd_build(args: argparse.Namespace, root: Path) -> int:
    _ = args
    graph_obj = write_compiled_artifacts(root)
    stats = graph_obj["stats"]
    print(
        f"Built KB artifacts: {stats['domains']} domains, {stats['topics']} topics, "
        f"{stats['edges']} edges, {stats['communities']} communities -> build/"
    )
    return 0


def cmd_bootstrap(args: argparse.Namespace, root: Path) -> int:
    start_ns = time.time_ns()
    text = assemble_bootstrap(root, args.profile)
    print(text)
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["bootstrap"],
        channel="cli",
        start_ns=start_ns,
        attributes={
            "kb.profile": args.profile,
            "kb.response_bytes": len(text.encode("utf-8")),
        },
    )
    return 0


def cmd_search(args: argparse.Namespace, root: Path) -> int:
    start_ns = time.time_ns()
    res = search_kb(
        root, args.query, profile=args.profile, limit=args.limit, expand_hops=args.expand
    )
    if args.json:
        out = json.dumps(res, indent=2, ensure_ascii=True)
    else:
        lines: list[str] = [f"Query: {res['query']}", "", "## Direct Matches"]
        if not res["direct"]:
            lines.append("- No direct matches.")
        lines.extend(
            f"- `{item['id']}` ({item['domain']} / {item['kind']}, score={item['score']}): "
            f"{item['title']} -- {item['summary_l0']}"
            for item in res["direct"]
        )
        if res["expanded"]:
            lines.extend(["", "## Graph-Expanded Context (PPR 1-2 hops)"])
            lines.extend(
                f"- `{item['id']}` ({item['domain']}, ppr={item['ppr_score']}): "
                f"{item['title']}\n  via: {item['via']}"
                for item in res["expanded"]
            )
        out = "\n".join(lines)
    print(out)
    direct = res.get("direct", [])
    attrs: dict[str, Any] = {
        "kb.query": args.query,
        "kb.profile": args.profile,
        "kb.hit_count": len(direct),
        "kb.expanded_count": len(res.get("expanded", [])),
        "kb.response_bytes": len(out.encode("utf-8")),
    }
    if direct:
        attrs["kb.top_id"] = direct[0]["id"]
        attrs["kb.top_score"] = direct[0]["score"]
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["search"],
        channel="cli",
        start_ns=start_ns,
        attributes=attrs,
    )
    return 0


def _format_topic_markdown(
    t: Topic,
    level: str,
    topics: list[Topic],
    sources: dict[str, dict[str, Any]],
) -> str:
    outgoing, incoming, _ = build_adjacency(topics)
    lines: list[str] = [
        f"# {t.title} (`{t.id}`)",
        (
            f"Domain: `{t.domain}` | Kind: `{t.kind}` | Profiles: `{', '.join(t.profiles)}` | "
            f"Updated: `{t.updated}`"
        ),
        f"ECU Families: `{', '.join(t.ecu_families)}`",
        "",
        t.l1_body if level == "l1" else t.full_body,
    ]

    if outgoing[t.id] or incoming[t.id]:
        lines.append("\n## Graph Relations")
        lines.extend(f"- `--[{e.type}]-->` `{e.target}`: {e.note}" for e in outgoing[t.id])
        lines.extend(f"- `<--[{e.type}]--` `{e.source}`: {e.note}" for e in incoming[t.id])

    if t.citations:
        lines.append("\n## Pinpoint Citations")
        lines.extend(f"- `{cit.source}` ({cit.section}): {cit.fact}" for cit in t.citations)

    lines.append("\n## Sources")
    for sid in t.sources:
        src = sources.get(sid)
        if src is not None:
            lines.append(f"- `{sid}` ({src['access']}): {src['title']} -- {src['url']}")
        else:
            lines.append(f"- `{sid}`")

    return "\n".join(lines)


def cmd_show(args: argparse.Namespace, root: Path) -> int:
    start_ns = time.time_ns()
    topics = load_topics(root)
    sources = load_sources(root)
    topic_by_id = {t.id: t for t in topics}
    if args.topic_id not in topic_by_id:
        msg = f"topic '{args.topic_id}' not found."
        print(f"Error: {msg}", file=sys.stderr)
        telemetry_mod.record_event(
            root,
            tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["show"],
            channel="cli",
            start_ns=start_ns,
            is_error=True,
            error_type="KeyError",
            error_message=msg,
            attributes={"kb.topic_id": args.topic_id, "kb.level": args.level},
        )
        return 1
    t = topic_by_id[args.topic_id]
    if args.level == "l0":
        out = f"`{t.id}` [{t.domain} / {t.kind}]: {t.summary_l0}"
    else:
        out = _format_topic_markdown(t, args.level, topics, sources)
    print(out)
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["show"],
        channel="cli",
        start_ns=start_ns,
        attributes={
            "kb.topic_id": args.topic_id,
            "kb.level": args.level,
            "kb.response_bytes": len(out.encode("utf-8")),
        },
    )
    return 0


def cmd_impact(args: argparse.Namespace, root: Path) -> int:
    start_ns = time.time_ns()
    try:
        res = trace_impact(root, args.topic_id, max_depth=args.depth)
    except KeyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        telemetry_mod.record_event(
            root,
            tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["impact"],
            channel="cli",
            start_ns=start_ns,
            is_error=True,
            error_type="KeyError",
            error_message=str(exc),
            attributes={"kb.topic_id": args.topic_id, "kb.depth": args.depth},
        )
        return 1
    if args.json:
        out = json.dumps(res, indent=2, ensure_ascii=True)
    else:
        lines = [f"# Impact Analysis for `{res['root']}` ({res['title']})"]
        if not res["impacted"]:
            lines.append("- No downstream impacts found.")
        lines.extend(
            f"{'  ' * (item['depth'] - 1)}- [hop {item['depth']}] `{item['id']}` "
            f"({item['domain']} / {item['kind']}) "
            f"via `{item['relation']}` from `{item['from']}`: {item['note']}"
            for item in res["impacted"]
        )
        out = "\n".join(lines)
    print(out)
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["impact"],
        channel="cli",
        start_ns=start_ns,
        attributes={
            "kb.topic_id": args.topic_id,
            "kb.depth": args.depth,
            "kb.hit_count": len(res.get("impacted", [])),
            "kb.response_bytes": len(out.encode("utf-8")),
        },
    )
    return 0


def cmd_path(args: argparse.Namespace, root: Path) -> int:
    start_ns = time.time_ns()
    try:
        res = find_path(root, args.from_id, args.to_id)
    except KeyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        telemetry_mod.record_event(
            root,
            tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["path"],
            channel="cli",
            start_ns=start_ns,
            is_error=True,
            error_type="KeyError",
            error_message=str(exc),
            attributes={"kb.from_id": args.from_id, "kb.to_id": args.to_id},
        )
        return 1
    if args.json:
        out = json.dumps(res, indent=2, ensure_ascii=True)
    else:
        lines = [f"# Path: `{res['from']}` -> `{res['to']}` (mode: {res['mode']})"]
        if res["mode"] == "unreachable":
            lines.append("- No path exists between these topics.")
        else:
            lines.extend(
                f"{idx}. `{step['from']}` {step['arrow']} `{step['to']}` -- {step['note']}"
                for idx, step in enumerate(res["steps"], start=1)
            )
        out = "\n".join(lines)
    print(out)
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["path"],
        channel="cli",
        start_ns=start_ns,
        attributes={
            "kb.from_id": args.from_id,
            "kb.to_id": args.to_id,
            "kb.path_mode": res.get("mode"),
            "kb.hop_count": len(res.get("steps", [])),
            "kb.response_bytes": len(out.encode("utf-8")),
        },
    )
    return 0


def cmd_diagnose(args: argparse.Namespace, root: Path) -> int:
    start_ns = time.time_ns()
    res = diagnose_symptom(root, args.symptom)
    if args.json:
        out = json.dumps(res, indent=2, ensure_ascii=True)
    else:
        lines = [f"# Symptom Diagnosis: {res['query']}"]
        if not res["matches"]:
            lines.append("- No matching symptom nodes found.")
        for m in res["matches"]:
            lines.append(f"\n## `{m['symptom_id']}` -- {m['title']}")
            lines.append(m["summary_l0"])
            if not m["causes"]:
                lines.append("- No linked root causes yet.")
            for c in m["causes"]:
                lines.append(f"- **Cause:** `{c['id']}` ({c['domain']}) -- {c['mechanism']}")
                if c["verify_first"]:
                    prereqs = ", ".join(f"`{p['id']}`" for p in c["verify_first"])
                    lines.append(f"  Verify prerequisites first: {prereqs}")
        out = "\n".join(lines)
    print(out)
    matches = res.get("matches", [])
    attrs: dict[str, Any] = {
        "kb.query": args.symptom,
        "kb.hit_count": len(matches),
        "kb.response_bytes": len(out.encode("utf-8")),
    }
    if matches:
        attrs["kb.top_id"] = matches[0]["symptom_id"]
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["diagnose"],
        channel="cli",
        start_ns=start_ns,
        attributes=attrs,
    )
    return 0


def cmd_list(args: argparse.Namespace, root: Path) -> int:
    start_ns = time.time_ns()
    domains = load_domains(root)
    topics = load_topics(root)
    by_dom: dict[str, list[Topic]] = collections.defaultdict(list)
    for t in topics:
        if args.profile == "all" or args.profile in t.profiles:
            by_dom[t.domain].append(t)

    lines: list[str] = []
    for dom in domains:
        if args.profile != "all" and args.profile not in dom["profiles"]:
            continue
        d_id = dom["id"]
        d_topics = sorted(by_dom.get(d_id, []), key=lambda x: x.id)
        lines.append(f"{d_id} ({len(d_topics)} topics) -- {dom['title']}")
        lines.extend(f"  - {t.id} [{t.kind}]: {t.title}" for t in d_topics)
    out = "\n".join(lines)
    print(out)
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["list"],
        channel="cli",
        start_ns=start_ns,
        attributes={
            "kb.profile": args.profile,
            "kb.response_bytes": len(out.encode("utf-8")),
        },
    )
    return 0


def cmd_sources(args: argparse.Namespace, root: Path) -> int:
    sources = load_sources(root)
    for sid in sorted(sources.keys()):
        s = sources[sid]
        if args.domain and args.domain not in s.get("domains", []):
            continue
        print(f"- {sid} [{s['access']}]: {s['title']} ({s['url']})")
    return 0


def _refs_status(_args: argparse.Namespace, root: Path, sources: dict[str, dict[str, Any]]) -> int:
    rows = refs_mod.refs_status(root, sources)
    print(
        f"{'SOURCE ID':30s} {'ACCESS':14s} {'FETCH':12s} "
        f"{'LOCK':13s} {'CACHE':13s} {'FILES':5s} {'TEXT KB':8s}"
    )
    print("-" * 101)
    for r in rows:
        print(
            f"{r['id']:30s} {r['access']:14s} {r['fetch_type']:12s} "
            f"{r['lock_status']:13s} {r['cache_state']:13s} "
            f"{r['text_files']:5d} {r['text_kb']:8.1f}"
        )
    return 0


def _refs_fetch(args: argparse.Namespace, root: Path, sources: dict[str, dict[str, Any]]) -> int:
    lock = refs_mod.load_lockfile(root)
    selected = [
        sid
        for sid in sorted(sources.keys())
        if (not args.id or sid == args.id)
        and (not args.domain or args.domain in sources[sid].get("domains", []))
    ]
    if not selected:
        print("No matching sources selected.", file=sys.stderr)
        return 1

    ok_count = 0
    fail_count = 0
    for sid in selected:
        meta = sources[sid]
        try:
            entry = refs_mod.fetch_source(
                root,
                sid,
                meta,
                force=args.force,
                reextract=args.reextract,
                timeout=args.timeout,
            )
            lock[sid] = entry
            ok_count += 1
            print(
                f"[OK]   {sid:28s} ({entry['fetch_type']}, {entry['status']}): "
                f"{entry['text_files']} text files, {entry['text_bytes'] / 1024:.1f} KB"
            )
        except (
            OSError,
            RuntimeError,
            ValueError,
            http.client.HTTPException,
            urllib.error.URLError,
            subprocess.SubprocessError,
        ) as exc:
            fail_count += 1
            print(f"[FAIL] {sid:28s}: {exc}", file=sys.stderr)

    refs_mod.save_lockfile(root, lock)
    print(f"Updated sources.lock.toml (ok={ok_count}, failed={fail_count}).")
    if fail_count > 0 and (args.strict or ok_count == 0):
        return 1
    return 0


def _refs_verify(args: argparse.Namespace, _root: Path, sources: dict[str, dict[str, Any]]) -> int:
    results = refs_mod.verify_source_urls(sources, only_id=args.id, timeout=args.timeout)
    ok_n = sum(1 for r in results if r["ok"])
    fail_n = len(results) - ok_n
    for r in results:
        tag = "OK  " if r["ok"] else "FAIL"
        code = r["status"] if r["status"] is not None else "ERR"
        extra = f" ({r['error']})" if r["error"] else ""
        print(f"[{tag}] {r['id']:28s} {code!s:4s} {r['url']}{extra}")
    print(f"Verified {len(results)} URL(s): ok={ok_n}, failed={fail_n}.")
    return 1 if fail_n > 0 and args.strict else 0


def _refs_search(args: argparse.Namespace, root: Path, _sources: dict[str, dict[str, Any]]) -> int:
    start_ns = time.time_ns()
    hits = refs_mod.search_raw_texts(root, args.query, source_id=args.id, limit=args.limit)
    if not hits:
        out = "No matches in raw/_text/ (run `python3 tools/kb.py refs fetch` first)."
    else:
        out = "\n".join(
            f"- [{h['source_id']}] {h['file']}:{h['line']}: {h['snippet']}" for h in hits
        )
    print(out)
    attrs: dict[str, Any] = {
        "kb.query": args.query,
        "kb.source_id": args.id,
        "kb.hit_count": len(hits),
        "kb.response_bytes": len(out.encode("utf-8")),
    }
    if hits:
        attrs["kb.top_id"] = hits[0]["source_id"]
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["refs_search"],
        channel="cli",
        start_ns=start_ns,
        attributes=attrs,
    )
    return 0


def _refs_coverage(
    _args: argparse.Namespace, root: Path, sources: dict[str, dict[str, Any]]
) -> int:
    domains = load_domains(root)
    rows = refs_mod.refs_coverage(root, domains, sources)
    print(f"{'DOMAIN':26s} {'HEALTH':6s} {'CACHED':8s} {'FILES':6s} {'TEXT KB':9s} SOURCES")
    print("-" * 100)
    for r in rows:
        ratio = f"{r['cached_sources']}/{r['linked_sources']}"
        srcs = ", ".join(r["cached_ids"][:MAX_COVERAGE_SOURCES_DISPLAY])
        extra = len(r["cached_ids"]) - MAX_COVERAGE_SOURCES_DISPLAY
        if extra > 0:
            srcs += f" (+{extra})"
        print(
            f"{r['domain']:26s} {r['health']:6s} {ratio:8s} "
            f"{r['text_files']:6d} {r['text_kb']:9.1f} {srcs}"
        )
    return 0


def _refs_links(args: argparse.Namespace, root: Path, _sources: dict[str, dict[str, Any]]) -> int:
    links = refs_mod.extract_links_from_raw(root, args.id, pattern=args.pattern)
    for link in links[: args.limit]:
        print(link)
    print(f"({len(links)} matching link(s) total)")
    return 0


def _refs_probe(args: argparse.Namespace, _root: Path, _sources: dict[str, dict[str, Any]]) -> int:
    links = refs_mod.probe_download_links(args.url, pattern=args.pattern, timeout=args.timeout)
    for link in links[: args.limit]:
        print(link)
    print(f"({len(links)} downloadable link(s) found on {args.url})")
    return 0


_REFS_HANDLERS = {
    "status": _refs_status,
    "fetch": _refs_fetch,
    "verify": _refs_verify,
    "search": _refs_search,
    "coverage": _refs_coverage,
    "links": _refs_links,
    "probe": _refs_probe,
}


def cmd_refs(args: argparse.Namespace, root: Path) -> int:
    sources = load_sources(root)
    handler = _REFS_HANDLERS.get(args.refs_command)
    if handler is None:
        return 1
    return handler(args, root, sources)


def cmd_bench(args: argparse.Namespace, root: Path) -> int:
    res = run_bench(root, bench_path=args.file)
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=True))
    else:
        s = res["search"]
        d = res["diagnose"]
        i = res["impact"]
        p = res["path"]
        status = "PASSED" if res["passed"] else "FAILED"
        print(
            f"KB bench {status}: search top-1={s['top1']}/{s['total']} "
            f"(top-3={s['top3']}/{s['total']}), diagnose={d['passed']}/{d['total']}, "
            f"impact={i['passed']}/{i['total']}, path={p['passed']}/{p['total']}."
        )
        for fail in res["failures"]:
            print(f"  - {fail}", file=sys.stderr)
    return 0 if res["passed"] else 1


def _cmd_calc_list(args: argparse.Namespace, root: Path, start_ns: int) -> int:
    if args.json:
        meta = {
            k: {
                "summary": v["summary"],
                "required": v["required"],
                "optional": v["optional"],
            }
            for k, v in sorted(calc_mod.CALCULATORS.items())
        }
        out = json.dumps(meta, indent=2, ensure_ascii=True)
    else:
        lines: list[str] = []
        for k, v in sorted(calc_mod.CALCULATORS.items()):
            req = ", ".join(v["required"])
            opt = ", ".join(v["optional"])
            lines.append(f"- {k}: {v['summary']}")
            lines.append(f"    required: {req} | optional: {opt}")
        out = "\n".join(lines)
    print(out)
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["calc"],
        channel="cli",
        start_ns=start_ns,
        attributes={
            "kb.calculator": "list",
            "kb.response_bytes": len(out.encode("utf-8")),
        },
    )
    return 0


def cmd_calc(args: argparse.Namespace, root: Path) -> int:
    start_ns = time.time_ns()
    calc_name = args.calc_command
    if calc_name == "list":
        return _cmd_calc_list(args, root, start_ns)

    skip = {"command", "calc_command", "func", "json", "root"}
    params = {k: v for k, v in vars(args).items() if k not in skip and v is not None}
    try:
        res = calc_mod.run_calculator(calc_name, params)
    except (KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        telemetry_mod.record_event(
            root,
            tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["calc"],
            channel="cli",
            start_ns=start_ns,
            is_error=True,
            error_type=type(exc).__name__,
            error_message=str(exc),
            attributes={"kb.calculator": calc_name},
        )
        return 1

    out = (
        json.dumps(res, indent=2, ensure_ascii=True)
        if args.json
        else calc_mod.format_calc_markdown(res)
    )
    print(out)
    telemetry_mod.record_event(
        root,
        tool_name=telemetry_mod.CLI_TO_CANONICAL_TOOL["calc"],
        channel="cli",
        start_ns=start_ns,
        attributes={
            "kb.calculator": calc_name,
            "kb.warning_count": len(res.get("warnings", [])),
            "kb.response_bytes": len(out.encode("utf-8")),
        },
    )
    return 0


def cmd_stats(args: argparse.Namespace, root: Path) -> int:
    events = telemetry_mod.load_events(root, days=args.days)
    feedback = telemetry_mod.load_feedback(root, days=args.days)
    all_topic_ids = {t.id for t in load_topics(root)}
    report = telemetry_mod.analyze_usage(
        events,
        days=args.days,
        low_score_threshold=args.low_score,
        all_topic_ids=all_topic_ids,
        feedback=feedback,
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=True))
    else:
        print(telemetry_mod.format_stats_report(report, gaps_only=args.gaps))
    return 0


def _feedback_add(args: argparse.Namespace, root: Path) -> int:
    try:
        entry = telemetry_mod.record_feedback(
            root,
            verdict=args.verdict,
            note=args.note,
            topic_id=args.topic,
            query=args.query,
            channel="cli",
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(entry, indent=2, ensure_ascii=True))
    else:
        print(
            f"Recorded feedback {entry['id']} [{entry['verdict']}] "
            f"({entry['status']}): {entry['note']}"
        )
    return 0


def _feedback_list(args: argparse.Namespace, root: Path) -> int:
    items = telemetry_mod.load_feedback(root, status=args.status, days=args.days)
    if args.json:
        print(json.dumps(items, indent=2, ensure_ascii=True))
        return 0
    if not items:
        print(f"No feedback entries found (status={args.status}).")
        return 0
    for item in items:
        tpart = f" topic=`{item['topic_id']}`" if item.get("topic_id") else ""
        qpart = f" query=`{item['query']}`" if item.get("query") else ""
        res_part = f" (resolved: {item['resolution']})" if item.get("resolution") else ""
        print(
            f"- `{item['id']}` [{item['verdict']} / {item['status']}]{tpart}{qpart}: "
            f"{item['note']}{res_part}"
        )
    return 0


def _feedback_resolve(args: argparse.Namespace, root: Path) -> int:
    try:
        updated = telemetry_mod.resolve_feedback(root, args.id, resolution=args.note)
    except KeyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(updated, indent=2, ensure_ascii=True))
    else:
        print(f"Resolved feedback {updated['id']}.")
    return 0


def cmd_feedback(args: argparse.Namespace, root: Path) -> int:
    handlers = {
        "add": _feedback_add,
        "list": _feedback_list,
        "resolve": _feedback_resolve,
    }
    handler = handlers.get(args.feedback_command)
    if handler is None:
        return 1
    return handler(args, root)


def cmd_check(args: argparse.Namespace, root: Path) -> int:
    errors = check_kb(root, require_fresh_build=not args.skip_build_check)
    if errors:
        print(f"KB check FAILED with {len(errors)} error(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    topics = load_topics(root)
    domains = load_domains(root)
    print(f"KB check PASSED ({len(domains)} domains, {len(topics)} topics, bootstrap budgets OK).")
    return 0
