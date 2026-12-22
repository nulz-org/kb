"""MCP server protocol metadata, tool schemas, and resource descriptors."""

from __future__ import annotations

from typing import Any

import calc as calc_mod
import kb
import telemetry as telemetry_mod

SERVER_NAME = "engine-calibration-kb"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

SERVER_INSTRUCTIONS = (
    "Use progressive disclosure (L0 -> L1 -> L2) instead of reading raw topic files:\n"
    "1. Start calibration, diagnostics, or ECU reverse-engineering tasks with "
    "engine_calibration_kb_bootstrap(profile) "
    "(profiles: si, diesel, hev, alt-fuel, motorsport, or all).\n"
    "2. For drivability or datalog symptoms, call "
    "engine_calibration_kb_diagnose_symptom(symptom) first to get ranked root "
    "causes and prerequisite checks; for concepts or OEM symbols, call "
    "engine_calibration_kb_search_topics(query).\n"
    "3. Inspect topic cards with engine_calibration_kb_get_topic(topic_id, level='l1') "
    "for equations, invariants, edges, and citations; escalate to level='l2' only when "
    "deep implementation detail is required.\n"
    "4. Before recommending calibration changes, call "
    "engine_calibration_kb_trace_impact(topic_id) or "
    "engine_calibration_kb_find_causal_path(from_id, to_id) to verify downstream "
    "coupling and safety constraints.\n"
    "5. Use engine_calibration_kb_calculate(calculator, params) for verified "
    "engineering math (knock_freq, injector, ethanol, air_mass, turbo, diesel_eoi, "
    "maf_scale, torque_power) and engine_calibration_kb_search_manuals(query) to "
    "verify pinpoint textbook or OEM manual passages.\n"
    "6. When a lookup reveals a missing topic, weak invariant, or discrepancy against "
    "silicon/manuals (or confirms a critical safety invariant), log it with "
    "engine_calibration_kb_log_feedback(verdict, note, topic_id, query)."
)

PROFILE_ENUM = ["all", *kb.VALID_PROFILES]

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "engine_calibration_kb_bootstrap",
        "description": (
            "Return compact O(1) Layer 0 startup context (core calibration invariants, ECU "
            "taxonomy, quick formulas, profile overlay, and domain routing map). Call first at "
            "the start of an ICE/ECU calibration or reverse-engineering task."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {
                    "type": "string",
                    "enum": PROFILE_ENUM,
                    "default": "all",
                    "description": "Powertrain profile overlay to load.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "engine_calibration_kb_search_topics",
        "description": (
            "Hybrid FTS5 BM25 + graph Personalized PageRank (1-2 hop) search over engine "
            "calibration topics, returning ranked direct matches and graph-expanded neighbors."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Technical search query."},
                "profile": {"type": "string", "enum": PROFILE_ENUM, "default": "all"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 6},
                "expand": {"type": "integer", "minimum": 0, "maximum": 10, "default": 4},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "engine_calibration_kb_get_topic",
        "description": (
            "Read a specific calibration topic card at L0 (1-line summary), L1 (core invariants, "
            "equations, graph relations, citations), or L2 (complete technical reference)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic_id": {"type": "string", "description": "Snake-case topic id."},
                "level": {
                    "type": "string",
                    "enum": ["l0", "l1", "l2"],
                    "default": "l1",
                },
            },
            "required": ["topic_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "engine_calibration_kb_diagnose_symptom",
        "description": (
            "Reverse-trace a drivability, mechanical, or datalog symptom to ranked physical root "
            "causes and mandatory calibration prerequisites to verify first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symptom": {
                    "type": "string",
                    "description": "Symptom topic id or free-text problem description.",
                }
            },
            "required": ["symptom"],
            "additionalProperties": False,
        },
    },
    {
        "name": "engine_calibration_kb_trace_impact",
        "description": (
            "Trace downstream physical, control, and symptom blast radius when modifying a topic "
            "or calibration subsystem."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic_id": {"type": "string", "description": "Starting topic id."},
                "depth": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
            },
            "required": ["topic_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "engine_calibration_kb_find_causal_path",
        "description": (
            "Find the shortest causal or dependency chain between two calibration topics."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_id": {"type": "string", "description": "Origin topic id."},
                "to_id": {"type": "string", "description": "Destination topic id."},
            },
            "required": ["from_id", "to_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "engine_calibration_kb_list_domains",
        "description": "List calibration domains and topic ids filtered by powertrain profile.",
        "inputSchema": {
            "type": "object",
            "properties": {"profile": {"type": "string", "enum": PROFILE_ENUM, "default": "all"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "engine_calibration_kb_search_manuals",
        "description": (
            "Full-text search across locally extracted primary engineering textbooks and OEM/ECU "
            "manuals under raw/_text/ (Heywood, Bosch, Guzzella, Isermann, Kiencke, MED9.1, etc.)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search terms."},
                "source_id": {
                    "type": "string",
                    "description": "Optional source id from sources.toml to scope search.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "engine_calibration_kb_calculate",
        "description": (
            "Run physics-grounded engine calibration calculators (knock_freq, injector, ethanol, "
            "air_mass, turbo, diesel_eoi, maf_scale, torque_power) or 'list' to inspect schemas."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "calculator": {
                    "type": "string",
                    "enum": ["list", *sorted(calc_mod.CALCULATORS.keys())],
                    "description": (
                        "Calculator name or 'list' to inspect available calculators and parameters."
                    ),
                },
                "params": {
                    "type": "object",
                    "description": (
                        "Keyword parameters for the chosen calculator (omitted for 'list')."
                    ),
                    "default": {},
                },
            },
            "required": ["calculator"],
            "additionalProperties": False,
        },
    },
    {
        "name": "engine_calibration_kb_log_feedback",
        "description": (
            "Record explicit KB quality feedback (helpful, partial, missing, or inaccurate) into "
            "the local improvement queue (logs/feedback.jsonl) and optional OTLP logs/metrics."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "verdict": {
                    "type": "string",
                    "enum": list(telemetry_mod.VALID_FEEDBACK_VERDICTS),
                    "description": "Outcome assessment of the KB lookup.",
                },
                "note": {
                    "type": "string",
                    "description": (
                        "Concise description of what worked, was missing,"
                        " or disagreed with hardware/manuals."
                    ),
                },
                "topic_id": {
                    "type": "string",
                    "description": "Optional related topic id.",
                },
                "query": {
                    "type": "string",
                    "description": "Optional triggering search query or symptom.",
                },
            },
            "required": ["verdict", "note"],
            "additionalProperties": False,
        },
    },
]

MCP_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "engine-calibration-kb://bootstrap/all",
        "name": "Full Calibration KB Bootstrap",
        "description": (
            "Core invariants, ECU taxonomy, quick formulas, all profile overlays, and routing map."
        ),
        "mimeType": "text/markdown",
    },
    {
        "uri": "engine-calibration-kb://graph/report",
        "name": "Compiled Knowledge Graph Report",
        "description": (
            "Domain coverage, God nodes, cross-domain bridges, communities, and topological order."
        ),
        "mimeType": "text/markdown",
    },
    {
        "uri": "engine-calibration-kb://domains",
        "name": "Calibration Domains Registry",
        "description": "Canonical JSON listing of all 15 domains and their topic summaries.",
        "mimeType": "application/json",
    },
]
