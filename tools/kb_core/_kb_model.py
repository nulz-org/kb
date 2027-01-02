"""Data models, schema constants, and Markdown/TOML parsers for engine-calibration-kb."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VALID_KINDS = frozenset(
    {
        "physics",
        "sensor",
        "actuator",
        "model",
        "control",
        "platform",
        "symptom",
        "procedure",
        "safety",
        "fuel",
    }
)

VALID_PROFILES = ("si", "diesel", "hev", "alt-fuel", "motorsport")
VALID_PROFILE_SET = frozenset(VALID_PROFILES)

VALID_ECU_FAMILIES = frozenset(
    {
        "standalone",
        "bosch_motronic",
        "bosch_edc",
        "siemens_ms4x",
        "hitachi_nissan",
        "denso_subaru",
        "gm_vve",
        "ford_hdfx",
        "saab_trionic",
        "hev_supervisor",
        "all",
    }
)

SEARCH_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "if",
        "in",
        "into",
        "is",
        "it",
        "my",
        "of",
        "on",
        "or",
        "should",
        "that",
        "the",
        "this",
        "to",
        "under",
        "vs",
        "what",
        "when",
        "where",
        "which",
        "why",
        "with",
    }
)

DOUBLE_NEGATIVE_ATDC_RE = re.compile(
    r"(?<![0-9])-\d+(?:\s*(?:to|->)\s*-\d+)?\s*deg\s*ATDC", re.IGNORECASE
)

VALID_EDGE_TYPES = frozenset(
    {
        "affects",
        "depends_on",
        "constrained_by",
        "causes_symptom",
        "implemented_by",
        "tradeoff_with",
        "related_to",
    }
)

EDGE_PPR_WEIGHTS: dict[str, float] = {
    "affects": 1.0,
    "causes_symptom": 1.0,
    "depends_on": 0.9,
    "constrained_by": 0.9,
    "tradeoff_with": 0.8,
    "implemented_by": 0.7,
    "related_to": 0.5,
}

BOOTSTRAP_SINGLE_BUDGET_BYTES = 24 * 1024
BOOTSTRAP_ALL_BUDGET_BYTES = 34 * 1024
SUMMARY_L0_MAX_CHARS = 220

CORE_BOOTSTRAP_FILES = (
    "00-core-invariants.md",
    "01-ecu-taxonomy.md",
    "02-formulas-quickref.md",
)


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    type: str
    note: str


@dataclass(frozen=True)
class Citation:
    source: str
    section: str
    fact: str


@dataclass
class Topic:
    id: str
    title: str
    domain: str
    kind: str
    profiles: list[str]
    ecu_families: list[str]
    keywords: list[str]
    sources: list[str]
    updated: str
    summary_l0: str
    edges: list[Edge]
    rel_path: str
    l1_body: str
    full_body: str
    headings: list[str] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)


def default_repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "domains.toml").is_file() and (parent / "topics").is_dir():
            return parent
    return here.parents[2]


def parse_domains_bytes(raw: bytes) -> list[dict[str, Any]]:
    data = tomllib.loads(raw.decode("utf-8"))
    domains = data.get("domains", [])
    if not isinstance(domains, list):
        raise ValueError("domains.toml must contain [[domains]] entries")
    return domains


def parse_sources_bytes(raw: bytes) -> dict[str, dict[str, Any]]:
    data = tomllib.loads(raw.decode("utf-8"))
    sources = data.get("sources", {})
    if not isinstance(sources, dict):
        raise ValueError("sources.toml must contain [sources.<id>] tables")
    return sources


def load_domains(root: Path) -> list[dict[str, Any]]:
    path = root / "domains.toml"
    return parse_domains_bytes(path.read_bytes())


def load_sources(root: Path) -> dict[str, dict[str, Any]]:
    path = root / "sources.toml"
    return parse_sources_bytes(path.read_bytes())


def split_frontmatter(text: str, rel_path: str) -> tuple[dict[str, Any], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "+++":
        raise ValueError(f"{rel_path}: missing opening '+++' TOML frontmatter delimiter")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "+++":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError(f"{rel_path}: missing closing '+++' TOML frontmatter delimiter")
    fm_text = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :]).strip()
    try:
        meta = tomllib.loads(fm_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{rel_path}: invalid TOML frontmatter: {exc}") from exc
    return meta, body


def extract_l1_and_headings(body: str) -> tuple[str, list[str]]:
    headings: list[str] = []
    l1_lines: list[str] = []
    in_l1 = False
    for line in body.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
            headings.append(heading)
            if heading.upper().startswith("L1:"):
                in_l1 = True
                l1_lines.append(line)
                continue
            if in_l1:
                in_l1 = False
        if in_l1:
            l1_lines.append(line)
    return "\n".join(l1_lines).strip(), headings


def parse_topic_text(text: str, rel_path: str) -> Topic:
    meta, body = split_frontmatter(text, rel_path)
    l1_body, headings = extract_l1_and_headings(body)

    topic_id = str(meta.get("id", "")).strip()
    raw_edges = meta.get("edges", [])
    edges: list[Edge] = [
        Edge(
            source=topic_id,
            target=str(item.get("target", "")).strip(),
            type=str(item.get("type", "")).strip(),
            note=str(item.get("note", "")).strip(),
        )
        for item in (raw_edges if isinstance(raw_edges, list) else [])
        if isinstance(item, dict)
    ]

    raw_citations = meta.get("citations", [])
    citations: list[Citation] = [
        Citation(
            source=str(item.get("source", "")).strip(),
            section=str(item.get("section", "")).strip(),
            fact=str(item.get("fact", "")).strip(),
        )
        for item in (raw_citations if isinstance(raw_citations, list) else [])
        if isinstance(item, dict)
    ]

    return Topic(
        id=topic_id,
        title=str(meta.get("title", "")).strip(),
        domain=str(meta.get("domain", "")).strip(),
        kind=str(meta.get("kind", "")).strip(),
        profiles=[str(x).strip() for x in meta.get("profiles", [])],
        ecu_families=[str(x).strip() for x in meta.get("ecu_families", [])],
        keywords=[str(x).strip() for x in meta.get("keywords", [])],
        sources=[str(x).strip() for x in meta.get("sources", [])],
        updated=str(meta.get("updated", "")).strip(),
        summary_l0=str(meta.get("summary_l0", "")).strip(),
        edges=edges,
        rel_path=rel_path,
        l1_body=l1_body,
        full_body=body,
        headings=headings,
        citations=citations,
    )


def parse_topic_file(path: Path, root: Path) -> Topic:
    rel_path = path.relative_to(root).as_posix()
    text = path.read_text(encoding="utf-8")
    return parse_topic_text(text, rel_path)


def load_topics(root: Path) -> list[Topic]:
    topics_dir = root / "topics"
    if not topics_dir.exists():
        return []
    paths = sorted(p for p in topics_dir.rglob("*.md") if p.is_file() and not p.is_symlink())
    return [parse_topic_file(p, root) for p in paths]
