"""In-process read-only ``engine-calibration-kb`` MCP extension for ``nulz studio``."""

from __future__ import annotations

import sqlite3
import threading
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    McpExtensionProvider,
    McpProtocolHandler,
    McpToolError,
    ToolRegistry,
    ToolSpec,
    ValidationError,
)

from .kb_store import ReadOnlyKbStore

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    _ToolHandler = Callable[[dict[str, Any]], object]

KB_MCP_SERVER_NAME = "engine-calibration-kb"
KB_EXTENSION_ID = "nulz.kb.mcp"
KB_EXTENSION_DISPLAY_NAME = "Engine Calibration Knowledge Base"

KB_SERVER_INSTRUCTIONS = (
    "Use progressive disclosure (L0 -> L1 -> L2) on the read-only engine-calibration-kb server:\n"
    "1. Start ICE/ECU calibration, datalog diagnosis, or physics tasks with "
    "engine_calibration_kb_bootstrap(profile) "
    "(profiles: si, diesel, hev, alt-fuel, motorsport, or all).\n"
    "2. For drivability or datalog symptoms, call "
    "engine_calibration_kb_diagnose_symptom(symptom) first to get ranked root causes "
    "and prerequisite checks; for concepts or OEM strategies, call "
    "engine_calibration_kb_search_topics(query).\n"
    "3. Inspect topic cards with engine_calibration_kb_get_topic(topic_id, level='l1') "
    "for equations, invariants, graph relations, and citations; escalate to level='l2' "
    "only when deep implementation detail is required.\n"
    "4. Before recommending calibration changes, call "
    "engine_calibration_kb_trace_impact(topic_id) or "
    "engine_calibration_kb_find_causal_path(from_id, to_id) to verify downstream "
    "coupling and safety constraints.\n"
    "5. Use engine_calibration_kb_calculate(calculator, params) for verified "
    "engineering math (knock_freq, injector, ethanol, air_mass, turbo, diesel_eoi, "
    "maf_scale, torque_power) and engine_calibration_kb_list_domains(profile) to browse domains."
)

KB_SYSTEM_PROMPT_FRAGMENT = (
    "Active knowledge plugin: Engine Calibration Knowledge Base "
    "(read-only MCP server `engine-calibration-kb`). "
    "For ICE/ECU calibration questions, datalog symptom diagnosis, control-loop coupling, "
    "or physics calculations, query `engine-calibration-kb` with progressive disclosure: "
    "call `engine_calibration_kb_bootstrap(profile)` for core invariants, "
    "`engine_calibration_kb_diagnose_symptom(symptom)` or "
    "`engine_calibration_kb_search_topics(query)` to locate topics, "
    '`engine_calibration_kb_get_topic(topic_id, level="l1"|"l2")` for equations and limits, '
    "`engine_calibration_kb_trace_impact(topic_id)` / "
    "`engine_calibration_kb_find_causal_path(from_id, to_id)` before proposing table edits, "
    "and `engine_calibration_kb_calculate(calculator, params)` for verified calibration math."
)


def _wrap_tool(fn: _ToolHandler) -> _ToolHandler:
    def _wrapped(arguments: dict[str, Any]) -> object:
        try:
            return fn(arguments)
        except (ValidationError, McpToolError):
            raise
        except (KeyError, ValueError, TypeError) as exc:
            raise ValidationError(str(exc)) from exc
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            raise McpToolError(str(exc)) from exc

    return _wrapped


def _build_tool_specs(store: ReadOnlyKbStore) -> tuple[ToolSpec, ...]:
    profile_enum = store.profile_enum()
    calc_enum = store.calculator_enum()
    return (
        ToolSpec(
            name="engine_calibration_kb_bootstrap",
            description=(
                "Return compact O(1) Layer 0 startup context (core calibration invariants, ECU "
                "taxonomy, quick formulas, profile overlay, and domain routing map). Call first "
                "at the start of an ICE/ECU calibration or reverse-engineering task."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "profile": {
                        "type": "string",
                        "enum": profile_enum,
                        "default": "all",
                        "description": "Powertrain profile overlay to load.",
                    }
                },
                "additionalProperties": False,
            },
            handler=_wrap_tool(lambda args: store.bootstrap(str(args.get("profile", "all")))),
            read_only=True,
            activity_label=lambda args: f"KB bootstrap ({args.get('profile', 'all')})",
        ),
        ToolSpec(
            name="engine_calibration_kb_search_topics",
            description=(
                "Hybrid FTS5 BM25 + graph Personalized PageRank (1-2 hop) search over engine "
                "calibration topics, returning ranked direct matches and graph-expanded neighbors."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Technical search query."},
                    "profile": {"type": "string", "enum": profile_enum, "default": "all"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 6},
                    "expand": {"type": "integer", "minimum": 0, "maximum": 10, "default": 4},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            handler=_wrap_tool(
                lambda args: store.search_topics(
                    str(args["query"]),
                    profile=str(args.get("profile", "all")),
                    limit=int(args.get("limit", 6)),
                    expand=int(args.get("expand", 4)),
                )
            ),
            read_only=True,
            activity_label=lambda args: f"KB search: {str(args.get('query', ''))[:48]}",
        ),
        ToolSpec(
            name="engine_calibration_kb_get_topic",
            description=(
                "Read a specific calibration topic card at L0 (1-line summary), L1 (core "
                "invariants, equations, graph relations, citations), or L2 (complete technical "
                "reference)."
            ),
            input_schema={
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
            handler=_wrap_tool(
                lambda args: store.get_topic(
                    str(args["topic_id"]),
                    level=str(args.get("level", "l1")),
                )
            ),
            read_only=True,
            activity_label=lambda args: (
                f"KB topic {args.get('topic_id', '')} ({args.get('level', 'l1')})"
            ),
        ),
        ToolSpec(
            name="engine_calibration_kb_diagnose_symptom",
            description=(
                "Reverse-trace a drivability, mechanical, or datalog symptom to ranked physical "
                "root causes and mandatory calibration prerequisites to verify first."
            ),
            input_schema={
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
            handler=_wrap_tool(lambda args: store.diagnose_symptom(str(args["symptom"]))),
            read_only=True,
            activity_label=lambda args: f"KB diagnose: {str(args.get('symptom', ''))[:48]}",
        ),
        ToolSpec(
            name="engine_calibration_kb_trace_impact",
            description=(
                "Trace downstream physical, control, and symptom blast radius when modifying a "
                "topic or calibration subsystem."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "topic_id": {"type": "string", "description": "Starting topic id."},
                    "depth": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
                },
                "required": ["topic_id"],
                "additionalProperties": False,
            },
            handler=_wrap_tool(
                lambda args: store.trace_impact(
                    str(args["topic_id"]),
                    depth=int(args.get("depth", 3)),
                )
            ),
            read_only=True,
            activity_label=lambda args: f"KB impact: {args.get('topic_id', '')}",
        ),
        ToolSpec(
            name="engine_calibration_kb_find_causal_path",
            description=(
                "Find the shortest causal or dependency chain between two calibration topics."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "from_id": {"type": "string", "description": "Origin topic id."},
                    "to_id": {"type": "string", "description": "Destination topic id."},
                },
                "required": ["from_id", "to_id"],
                "additionalProperties": False,
            },
            handler=_wrap_tool(
                lambda args: store.find_causal_path(
                    str(args["from_id"]),
                    str(args["to_id"]),
                )
            ),
            read_only=True,
            activity_label=lambda args: (
                f"KB path: {args.get('from_id', '')} -> {args.get('to_id', '')}"
            ),
        ),
        ToolSpec(
            name="engine_calibration_kb_list_domains",
            description="List calibration domains and topic ids filtered by powertrain profile.",
            input_schema={
                "type": "object",
                "properties": {
                    "profile": {"type": "string", "enum": profile_enum, "default": "all"}
                },
                "additionalProperties": False,
            },
            handler=_wrap_tool(
                lambda args: store.list_domains(profile=str(args.get("profile", "all")))
            ),
            read_only=True,
            activity_label=lambda args: f"KB domains ({args.get('profile', 'all')})",
        ),
        ToolSpec(
            name="engine_calibration_kb_calculate",
            description=(
                "Run physics-grounded engine calibration calculators (knock_freq, injector, "
                "ethanol, air_mass, turbo, diesel_eoi, maf_scale, torque_power) or 'list' to "
                "inspect schemas."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "calculator": {
                        "type": "string",
                        "enum": calc_enum,
                        "description": (
                            "Calculator name or 'list' to inspect available calculators and "
                            "parameters."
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
            handler=_wrap_tool(
                lambda args: store.calculate(
                    str(args["calculator"]),
                    args.get("params") if "params" in args else {},
                )
            ),
            read_only=True,
            activity_label=lambda args: f"KB calc: {args.get('calculator', '')}",
        ),
    )


def build_kb_mcp_handler(
    store: ReadOnlyKbStore,
    *,
    server_version: str = "1.0.0",
) -> McpProtocolHandler:
    """Build a strictly read-only in-process MCP protocol handler for ``engine-calibration-kb``."""
    registry = ToolRegistry()
    for spec in _build_tool_specs(store):
        registry.register(spec)
    return McpProtocolHandler(
        registry,
        server_name=KB_MCP_SERVER_NAME,
        server_version=server_version,
        instructions=KB_SERVER_INSTRUCTIONS,
    )


class KbMcpExtensionProvider(McpExtensionProvider):
    """Contributes the in-process ``engine-calibration-kb`` read-only MCP server and prompt."""

    extension_id = KB_EXTENSION_ID
    display_name = KB_EXTENSION_DISPLAY_NAME

    def __init__(
        self,
        *,
        store: ReadOnlyKbStore | None = None,
        server_version: str = "1.0.0",
    ) -> None:
        self._store = store if store is not None else ReadOnlyKbStore()
        self._server_version = server_version
        self._lock = threading.Lock()
        self._handler: McpProtocolHandler | None = None

    def _get_handler(self) -> McpProtocolHandler:
        handler = self._handler
        if handler is not None:
            return handler
        with self._lock:
            if self._handler is None:
                self._handler = build_kb_mcp_handler(
                    self._store,
                    server_version=self._server_version,
                )
            return self._handler

    def build_readonly_servers(
        self,
        agent_settings: object = None,
    ) -> Mapping[str, McpProtocolHandler]:
        del agent_settings
        return {KB_MCP_SERVER_NAME: self._get_handler()}

    def system_prompt_fragment(self, agent_settings: object = None) -> str:
        del agent_settings
        return KB_SYSTEM_PROMPT_FRAGMENT


__all__ = [
    "KB_EXTENSION_DISPLAY_NAME",
    "KB_EXTENSION_ID",
    "KB_MCP_SERVER_NAME",
    "KB_SERVER_INSTRUCTIONS",
    "KB_SYSTEM_PROMPT_FRAGMENT",
    "KbMcpExtensionProvider",
    "build_kb_mcp_handler",
]
