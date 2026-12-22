#!/usr/bin/env python3
"""Zero-dependency CLI and graph compiler for engine-calibration-kb.

Requires Python 3.11+ standard library only (tomllib, sqlite3, json, argparse).
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import telemetry as telemetry_mod
from _kb_cli import (
    cmd_bench,
    cmd_bootstrap,
    cmd_build,
    cmd_calc,
    cmd_check,
    cmd_diagnose,
    cmd_feedback,
    cmd_impact,
    cmd_list,
    cmd_path,
    cmd_refs,
    cmd_search,
    cmd_show,
    cmd_sources,
    cmd_stats,
)
from _kb_graph import (
    assemble_bootstrap,
    build_adjacency,
    build_sqlite_index,
    compile_graph_data,
    compute_betweenness,
    compute_pagerank,
    detect_communities,
    render_graph_report,
    topological_depends_on,
    write_compiled_artifacts,
)
from _kb_model import (
    BOOTSTRAP_ALL_BUDGET_BYTES,
    BOOTSTRAP_SINGLE_BUDGET_BYTES,
    CORE_BOOTSTRAP_FILES,
    DOUBLE_NEGATIVE_ATDC_RE,
    EDGE_PPR_WEIGHTS,
    SEARCH_STOPWORDS,
    SUMMARY_L0_MAX_CHARS,
    VALID_ECU_FAMILIES,
    VALID_EDGE_TYPES,
    VALID_KINDS,
    VALID_PROFILE_SET,
    VALID_PROFILES,
    Citation,
    Edge,
    Topic,
    default_repo_root,
    extract_l1_and_headings,
    load_domains,
    load_sources,
    load_topics,
    parse_topic_file,
    split_frontmatter,
)
from _kb_query import (
    diagnose_symptom,
    ensure_index,
    extract_query_tokens,
    find_path,
    sanitize_fts_query,
    search_kb,
    trace_impact,
)
from _kb_validate import check_kb, run_bench

__all__ = [
    "BOOTSTRAP_ALL_BUDGET_BYTES",
    "BOOTSTRAP_SINGLE_BUDGET_BYTES",
    "CORE_BOOTSTRAP_FILES",
    "DOUBLE_NEGATIVE_ATDC_RE",
    "EDGE_PPR_WEIGHTS",
    "SEARCH_STOPWORDS",
    "SUMMARY_L0_MAX_CHARS",
    "VALID_ECU_FAMILIES",
    "VALID_EDGE_TYPES",
    "VALID_KINDS",
    "VALID_PROFILES",
    "VALID_PROFILE_SET",
    "Citation",
    "Edge",
    "Topic",
    "assemble_bootstrap",
    "build_adjacency",
    "build_parser",
    "build_sqlite_index",
    "check_kb",
    "cmd_bench",
    "cmd_bootstrap",
    "cmd_build",
    "cmd_calc",
    "cmd_check",
    "cmd_diagnose",
    "cmd_feedback",
    "cmd_impact",
    "cmd_list",
    "cmd_path",
    "cmd_refs",
    "cmd_search",
    "cmd_show",
    "cmd_sources",
    "cmd_stats",
    "compile_graph_data",
    "compute_betweenness",
    "compute_pagerank",
    "default_repo_root",
    "detect_communities",
    "diagnose_symptom",
    "ensure_index",
    "extract_l1_and_headings",
    "extract_query_tokens",
    "find_path",
    "load_domains",
    "load_sources",
    "load_topics",
    "main",
    "parse_topic_file",
    "render_graph_report",
    "run_bench",
    "sanitize_fts_query",
    "search_kb",
    "split_frontmatter",
    "topological_depends_on",
    "trace_impact",
    "write_compiled_artifacts",
]


def _add_core_subparsers(sub: argparse._SubParsersAction[Any]) -> None:
    sp = sub.add_parser(
        "build", help="Compile graph.json, GRAPH_REPORT.md, tree.json, and index.sqlite"
    )
    sp.set_defaults(func=cmd_build)

    sp = sub.add_parser("bootstrap", help="Output compact startup context for an agent")
    sp.add_argument("--profile", default="all", choices=("all", *VALID_PROFILES))
    sp.set_defaults(func=cmd_bootstrap)

    sp = sub.add_parser("search", help="Search topics with FTS5 BM25 + graph Personalized PageRank")
    sp.add_argument("query", help="Search query string")
    sp.add_argument("--profile", default="all", choices=("all", *VALID_PROFILES))
    sp.add_argument("--limit", type=int, default=8)
    sp.add_argument("--expand", type=int, default=5)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("show", help="Show a topic at L0, L1, or L2 level")
    sp.add_argument("topic_id", help="Topic id")
    sp.add_argument("--level", default="l1", choices=("l0", "l1", "l2"))
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("impact", help="Trace physical and calibration impact of changing a topic")
    sp.add_argument("topic_id", help="Topic id")
    sp.add_argument("--depth", type=int, default=3)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_impact)

    sp = sub.add_parser("path", help="Find shortest causal/dependency path between two topics")
    sp.add_argument("from_id", help="Starting topic id")
    sp.add_argument("to_id", help="Target topic id")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_path)

    sp = sub.add_parser("diagnose", help="Reverse-trace root causes for a symptom")
    sp.add_argument("symptom", help="Symptom id or free-text description")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_diagnose)

    sp = sub.add_parser("list", help="List domains and topics")
    sp.add_argument("--profile", default="all", choices=("all", *VALID_PROFILES))
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("sources", help="List registered provenance sources")
    sp.add_argument("--domain", default=None, help="Filter by domain id")
    sp.set_defaults(func=cmd_sources)

    sp = sub.add_parser(
        "check", help="Validate schema, links, DAG acyclicity, budgets, and build freshness"
    )
    sp.add_argument("--skip-build-check", action="store_true")
    sp.set_defaults(func=cmd_check)

    sp = sub.add_parser(
        "bench", help="Run retrieval, diagnosis, impact, and path regression benchmarks"
    )
    sp.add_argument(
        "--file", type=Path, default=None, help="Optional path to custom benchmark TOML file"
    )
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_bench)

    sp = sub.add_parser("stats", help="Analyze local usage telemetry and KB improvement gaps")
    sp.add_argument(
        "--days", type=int, default=None, help="Limit report to events within the last N days"
    )
    sp.add_argument(
        "--gaps", action="store_true", help="Show only improvement-loop gaps and suggestions"
    )
    sp.add_argument(
        "--low-score",
        type=float,
        default=telemetry_mod.DEFAULT_LOW_SCORE_THRESHOLD,
        help="Top-score threshold below which search hits are flagged as weak",
    )
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_stats)


def _add_refs_subparsers(sub: argparse._SubParsersAction[Any]) -> None:
    sp_refs = sub.add_parser("refs", help="Manage local raw/ reference cache and sources.lock.toml")
    refs_sub = sp_refs.add_subparsers(dest="refs_command", required=True)

    r_status = refs_sub.add_parser("status", help="Show cache and lock status of all sources")
    r_status.set_defaults(func=cmd_refs)

    r_fetch = refs_sub.add_parser(
        "fetch", help="Download open sources into raw/ and update sources.lock.toml"
    )
    r_fetch.add_argument("--id", default=None, help="Fetch only one source id")
    r_fetch.add_argument("--domain", default=None, help="Fetch sources covering a specific domain")
    r_fetch.add_argument("--force", action="store_true", help="Re-download even if cached")
    r_fetch.add_argument(
        "--reextract",
        action="store_true",
        help="Re-unpack existing installer in raw/ without re-downloading",
    )
    r_fetch.add_argument("--timeout", type=int, default=30)
    r_fetch.add_argument("--strict", action="store_true", help="Exit non-zero if any source fails")
    r_fetch.set_defaults(func=cmd_refs)

    r_verify = refs_sub.add_parser("verify", help="Verify HTTP reachability of open source URLs")
    r_verify.add_argument("--id", default=None, help="Verify only one source id")
    r_verify.add_argument("--timeout", type=int, default=12)
    r_verify.add_argument("--strict", action="store_true", help="Exit non-zero if any URL fails")
    r_verify.set_defaults(func=cmd_refs)

    r_search = refs_sub.add_parser("search", help="Search extracted plain texts under raw/_text/")
    r_search.add_argument("query", help="Search terms")
    r_search.add_argument("--id", default=None, help="Limit search to one source id")
    r_search.add_argument("--limit", type=int, default=15)
    r_search.set_defaults(func=cmd_refs)

    r_cov = refs_sub.add_parser("coverage", help="Report local reference text coverage per domain")
    r_cov.set_defaults(func=cmd_refs)

    r_links = refs_sub.add_parser(
        "links", help="Extract href links from downloaded raw/<id>/*.html"
    )
    r_links.add_argument("id", help="Source id")
    r_links.add_argument("--pattern", default=None, help="Optional regex filter")
    r_links.add_argument("--limit", type=int, default=60)
    r_links.set_defaults(func=cmd_refs)

    r_probe = refs_sub.add_parser(
        "probe", help="Discover direct PDF/EXE/MSI/ZIP/CHM links on a vendor page"
    )
    r_probe.add_argument("url", help="Vendor downloads page URL")
    r_probe.add_argument("--pattern", default=None, help="Optional regex filter")
    r_probe.add_argument("--timeout", type=int, default=15)
    r_probe.add_argument("--limit", type=int, default=50)
    r_probe.set_defaults(func=cmd_refs)


def _add_feedback_subparsers(sub: argparse._SubParsersAction[Any]) -> None:
    sp_fb = sub.add_parser("feedback", help="Record, list, or resolve explicit KB quality feedback")
    fb_sub = sp_fb.add_subparsers(dest="feedback_command", required=True)

    f_add = fb_sub.add_parser("add", help="Record explicit feedback on KB usefulness or gaps")
    f_add.add_argument("--verdict", required=True, choices=telemetry_mod.VALID_FEEDBACK_VERDICTS)
    f_add.add_argument(
        "--note", required=True, help="Short description of the gap, error, or helpful fact"
    )
    f_add.add_argument("--topic", default=None, help="Optional related topic id")
    f_add.add_argument("--query", default=None, help="Optional triggering query or symptom")
    f_add.add_argument("--json", action="store_true")
    f_add.set_defaults(func=cmd_feedback)

    f_list = fb_sub.add_parser("list", help="List recorded feedback entries")
    f_list.add_argument("--status", default="open", choices=("open", "resolved", "all"))
    f_list.add_argument(
        "--days", type=int, default=None, help="Limit to entries within the last N days"
    )
    f_list.add_argument("--json", action="store_true")
    f_list.set_defaults(func=cmd_feedback)

    f_res = fb_sub.add_parser("resolve", help="Mark a feedback item as resolved")
    f_res.add_argument("id", help="Feedback id (e.g., fb_1a2b3c4d)")
    f_res.add_argument("--note", default=None, help="Optional resolution summary")
    f_res.add_argument("--json", action="store_true")
    f_res.set_defaults(func=cmd_feedback)


def _add_calc_subparsers_part1(calc_sub: argparse._SubParsersAction[Any]) -> None:
    c_list = calc_sub.add_parser("list", help="List available calculators and their parameters")
    c_list.add_argument("--json", action="store_true")
    c_list.set_defaults(func=cmd_calc)

    c_kf = calc_sub.add_parser("knock_freq", help="Draper cylinder acoustic knock frequency modes")
    c_kf.add_argument("--bore-mm", type=float, required=True, help="Cylinder bore diameter in mm")
    c_kf.add_argument(
        "--c-sound-m-s",
        type=float,
        default=978.0,
        help="Burned-gas speed of sound in m/s (950-1050)",
    )
    c_kf.add_argument("--json", action="store_true")
    c_kf.set_defaults(func=cmd_calc)

    c_inj = calc_sub.add_parser(
        "injector", help="Injector dP Bernoulli scaling, PW, IDC%%, and Bosch KRKTE"
    )
    c_inj.add_argument(
        "--rated-cc-min", type=float, required=True, help="Rated volumetric flow in cc/min"
    )
    c_inj.add_argument(
        "--dp-rated-bar", type=float, default=3.0, help="Rated differential pressure in bar"
    )
    c_inj.add_argument(
        "--dp-actual-bar", type=float, default=None, help="Actual differential pressure in bar"
    )
    c_inj.add_argument(
        "--rho-fuel-g-cc",
        type=float,
        default=0.745,
        help="Fuel density in g/cc (E0 ~0.745, E85 ~0.782)",
    )
    c_inj.add_argument(
        "--rpm", type=float, default=None, help="Engine speed in RPM (for cycle time / IDC)"
    )
    c_inj.add_argument(
        "--fuel-mg-stroke",
        type=float,
        default=None,
        help="Required fuel mass per cylinder cycle in mg",
    )
    c_inj.add_argument(
        "--dead-time-ms", type=float, default=1.0, help="Injector dead-time (latency) in ms"
    )
    c_inj.add_argument(
        "--spw-adder-ms", type=float, default=0.0, help="Short-pulsewidth adder in ms"
    )
    c_inj.add_argument(
        "--disp-l", type=float, default=None, help="Total engine displacement in liters (for KRKTE)"
    )
    c_inj.add_argument("--cylinders", type=int, default=None, help="Cylinder count (for KRKTE)")
    c_inj.add_argument(
        "--afr-stoich", type=float, default=14.7, help="Stoichiometric AFR (for KRKTE)"
    )
    c_inj.add_argument("--json", action="store_true")
    c_inj.set_defaults(func=cmd_calc)

    c_eth = calc_sub.add_parser(
        "ethanol", help="Flex-fuel E0-E100 blend stoichiometry, density, and flow ratios"
    )
    c_eth.add_argument(
        "--e-pct", type=float, required=True, help="Target ethanol volume percentage (0-100)"
    )
    c_eth.add_argument(
        "--base-pct",
        type=float,
        default=0.0,
        help="Baseline reference ethanol %% (0 for E0, 10 for E10)",
    )
    c_eth.add_argument("--lambda-target", type=float, default=1.0, help="Target lambda")
    c_eth.add_argument("--json", action="store_true")
    c_eth.set_defaults(func=cmd_calc)


def _add_calc_air_turbo_subparsers(calc_sub: argparse._SubParsersAction[Any]) -> None:
    c_air = calc_sub.add_parser(
        "air_mass", help="Cylinder air mass (mg/stroke), load (g/rev, rl%%), and fuel mass"
    )
    c_air.add_argument(
        "--cylinders", type=int, required=True, help="Number of cylinders (4-stroke)"
    )
    c_air.add_argument("--disp-l", type=float, default=None, help="Total displacement in liters")
    c_air.add_argument(
        "--map-kpa", type=float, default=None, help="Manifold absolute pressure in kPa (SD mode)"
    )
    c_air.add_argument(
        "--ve", type=float, default=0.9, help="Volumetric efficiency fraction (e.g., 0.95)"
    )
    c_air.add_argument("--iat-c", type=float, default=30.0, help="Intake air temperature in C")
    c_air.add_argument(
        "--ect-c", type=float, default=None, help="Coolant temperature in C (optional blend)"
    )
    c_air.add_argument(
        "--c-blend", type=float, default=0.0, help="ECT charge-temp blend factor (0..1)"
    )
    c_air.add_argument("--maf-g-s", type=float, default=None, help="Measured MAF in g/s (MAF mode)")
    c_air.add_argument("--rpm", type=float, default=None, help="Engine speed in RPM")
    c_air.add_argument("--afr-stoich", type=float, default=14.7, help="Stoichiometric AFR")
    c_air.add_argument("--lambda-target", type=float, default=1.0, help="Target lambda")
    c_air.add_argument("--json", action="store_true")
    c_air.set_defaults(func=cmd_calc)

    c_turbo = calc_sub.add_parser(
        "turbo", help="Compressor PR, outlet temp, intercooler outlet, and corrected flow"
    )
    c_turbo.add_argument(
        "--map-kpa", type=float, required=True, help="Target intake manifold absolute pressure kPa"
    )
    c_turbo.add_argument(
        "--baro-kpa", type=float, default=101.325, help="Ambient barometric pressure in kPa"
    )
    c_turbo.add_argument(
        "--dp-filter-kpa", type=float, default=2.0, help="Air filter/inlet depression in kPa"
    )
    c_turbo.add_argument(
        "--dp-ic-kpa", type=float, default=5.0, help="Intercooler + piping pressure drop in kPa"
    )
    c_turbo.add_argument(
        "--dp-throttle-kpa", type=float, default=0.0, help="Throttle pressure drop in kPa"
    )
    c_turbo.add_argument(
        "--t-in-c", type=float, default=25.0, help="Compressor inlet temperature in C"
    )
    c_turbo.add_argument(
        "--eta-comp", type=float, default=0.72, help="Compressor isentropic efficiency (0..1)"
    )
    c_turbo.add_argument(
        "--eps-ic", type=float, default=0.75, help="Intercooler thermal effectiveness (0..1)"
    )
    c_turbo.add_argument(
        "--t-amb-c", type=float, default=None, help="Ambient temperature across intercooler in C"
    )
    c_turbo.add_argument(
        "--maf-g-s", type=float, default=None, help="Actual mass airflow in g/s (optional)"
    )
    c_turbo.add_argument("--json", action="store_true")
    c_turbo.set_defaults(func=cmd_calc)


def _add_calc_diesel_maf_tp_subparsers(calc_sub: argparse._SubParsersAction[Any]) -> None:
    c_eoi = calc_sub.add_parser(
        "diesel_eoi", help="Diesel injection duration [deg], EOI [deg ATDC], and smoke AFR"
    )
    c_eoi.add_argument("--rpm", type=float, required=True, help="Engine speed in RPM")
    c_eoi.add_argument(
        "--duration-us", type=float, required=True, help="Energizing duration in microseconds"
    )
    c_eoi.add_argument(
        "--soi-btdc",
        type=float,
        required=True,
        help="Start of injection in deg BTDC (positive = BTDC)",
    )
    c_eoi.add_argument(
        "--iq-mg", type=float, default=None, help="Injected fuel quantity in mg/stroke"
    )
    c_eoi.add_argument("--cylinders", type=int, default=4, help="Number of cylinders")
    c_eoi.add_argument(
        "--bsfc-g-kwh", type=float, default=215.0, help="Assumed diesel BSFC in g/(kW*h)"
    )
    c_eoi.add_argument(
        "--air-mg-stroke",
        type=float,
        default=None,
        help="Cylinder air mass in mg/stroke for smoke AFR",
    )
    c_eoi.add_argument("--json", action="store_true")
    c_eoi.set_defaults(func=cmd_calc)

    c_maf = calc_sub.add_parser(
        "maf_scale", help="MAF housing diameter area-ratio scaling estimate"
    )
    c_maf.add_argument(
        "--d-old-mm", type=float, required=True, help="Original MAF housing inner diameter in mm"
    )
    c_maf.add_argument(
        "--d-new-mm", type=float, required=True, help="New MAF housing inner diameter in mm"
    )
    c_maf.add_argument(
        "--maf-old-g-s",
        type=float,
        default=None,
        help="Optional flow point at original diameter in g/s",
    )
    c_maf.add_argument("--json", action="store_true")
    c_maf.set_defaults(func=cmd_calc)

    c_tp = calc_sub.add_parser(
        "torque_power", help="Torque, power (kW/hp/PS), 4-stroke BMEP, and BSFC conversion"
    )
    c_tp.add_argument("--rpm", type=float, required=True, help="Engine speed in RPM")
    c_tp.add_argument("--torque-nm", type=float, default=None, help="Brake torque in Nm")
    c_tp.add_argument("--power-kw", type=float, default=None, help="Brake power in kW")
    c_tp.add_argument(
        "--disp-l", type=float, default=None, help="Total displacement in liters (for BMEP)"
    )
    c_tp.add_argument(
        "--fuel-g-s", type=float, default=None, help="Total fuel flow in g/s (for BSFC)"
    )
    c_tp.add_argument("--json", action="store_true")
    c_tp.set_defaults(func=cmd_calc)


def _add_calc_subparsers(sub: argparse._SubParsersAction[Any]) -> None:
    sp_calc = sub.add_parser(
        "calc", help="Run physics-grounded calibration engineering calculators"
    )
    calc_sub = sp_calc.add_subparsers(dest="calc_command", required=True)
    _add_calc_subparsers_part1(calc_sub)
    _add_calc_air_turbo_subparsers(calc_sub)
    _add_calc_diesel_maf_tp_subparsers(calc_sub)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Engine Calibration Knowledge Base CLI")
    p.add_argument("--root", type=Path, default=None, help="Override KB repository root path")
    sub = p.add_subparsers(dest="command", required=True)
    _add_core_subparsers(sub)
    _add_refs_subparsers(sub)
    _add_feedback_subparsers(sub)
    _add_calc_subparsers(sub)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = args.root.resolve() if args.root else default_repo_root()
    return int(args.func(args, root))


if __name__ == "__main__":
    raise SystemExit(main())
