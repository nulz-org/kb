#!/usr/bin/env python3
"""Zero-dependency local MCP (Model Context Protocol) server over stdio for engine-calibration-kb.

Requires Python 3.11+ standard library only. Speaks JSON-RPC 2.0 over stdin/stdout
(supporting both newline-delimited JSON-RPC and Content-Length framed messages).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, BinaryIO

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import calc as calc_mod  # noqa: E402
import kb  # noqa: E402
import refs as refs_mod  # noqa: E402
import telemetry as telemetry_mod  # noqa: E402
from _mcp_schema import (  # noqa: E402
    MCP_RESOURCES,
    MCP_TOOLS,
    PROFILE_ENUM,
    PROTOCOL_VERSION,
    SERVER_INSTRUCTIONS,
    SERVER_NAME,
    SERVER_VERSION,
)

__all__ = [
    "MCP_RESOURCES",
    "MCP_TOOLS",
    "PROFILE_ENUM",
    "PROTOCOL_VERSION",
    "SERVER_INSTRUCTIONS",
    "SERVER_NAME",
    "SERVER_VERSION",
    "dispatch_tool",
    "handle_request",
    "main",
    "read_resource",
    "serve_stdio",
]


def _render_show(root: Path, topic_id: str, level: str) -> str:
    topics = kb.load_topics(root)
    sources = kb.load_sources(root)
    topic_by_id = {t.id: t for t in topics}
    if topic_id not in topic_by_id:
        raise KeyError(f"Topic '{topic_id}' not found")
    t = topic_by_id[topic_id]
    outgoing, incoming, _ = kb.build_adjacency(topics)

    if level == "l0":
        return f"`{t.id}` [{t.domain} / {t.kind}]: {t.summary_l0}"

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


def _render_list(root: Path, profile: str) -> str:
    domains = kb.load_domains(root)
    topics = kb.load_topics(root)
    by_dom: dict[str, list[kb.Topic]] = {}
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


def _tool_bootstrap(
    root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    profile = str(arguments.get("profile", "all"))
    attrs["kb.profile"] = profile
    return kb.assemble_bootstrap(root, profile), False, None, None


def _tool_search_topics(
    root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    query = str(arguments["query"])
    profile = str(arguments.get("profile", "all"))
    limit = int(arguments.get("limit", 6))
    expand = int(arguments.get("expand", 4))
    attrs["kb.query"] = query
    attrs["kb.profile"] = profile
    res = kb.search_kb(root, query, profile=profile, limit=limit, expand_hops=expand)
    direct = res.get("direct", [])
    attrs["kb.hit_count"] = len(direct)
    attrs["kb.expanded_count"] = len(res.get("expanded", []))
    if direct:
        attrs["kb.top_id"] = direct[0]["id"]
        attrs["kb.top_score"] = direct[0]["score"]
    return json.dumps(res, indent=2, ensure_ascii=True), False, None, None


def _tool_get_topic(
    root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    topic_id = str(arguments["topic_id"])
    level = str(arguments.get("level", "l1"))
    attrs["kb.topic_id"] = topic_id
    attrs["kb.level"] = level
    if level not in ("l0", "l1", "l2"):
        msg = f"Invalid level '{level}'. Expected l0, l1, or l2."
        return msg, True, "ValueError", msg
    return _render_show(root, topic_id, level), False, None, None


def _tool_diagnose_symptom(
    root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    symptom = str(arguments["symptom"])
    attrs["kb.query"] = symptom
    res = kb.diagnose_symptom(root, symptom)
    matches = res.get("matches", [])
    attrs["kb.hit_count"] = len(matches)
    if matches:
        attrs["kb.top_id"] = matches[0]["symptom_id"]
    return json.dumps(res, indent=2, ensure_ascii=True), False, None, None


def _tool_trace_impact(
    root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    topic_id = str(arguments["topic_id"])
    depth = int(arguments.get("depth", 3))
    attrs["kb.topic_id"] = topic_id
    attrs["kb.depth"] = depth
    res = kb.trace_impact(root, topic_id, max_depth=depth)
    attrs["kb.hit_count"] = len(res.get("impacted", []))
    return json.dumps(res, indent=2, ensure_ascii=True), False, None, None


def _tool_find_causal_path(
    root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    from_id = str(arguments["from_id"])
    to_id = str(arguments["to_id"])
    attrs["kb.from_id"] = from_id
    attrs["kb.to_id"] = to_id
    res = kb.find_path(root, from_id, to_id)
    attrs["kb.path_mode"] = res.get("mode")
    attrs["kb.hop_count"] = len(res.get("steps", []))
    return json.dumps(res, indent=2, ensure_ascii=True), False, None, None


def _tool_list_domains(
    root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    profile = str(arguments.get("profile", "all"))
    attrs["kb.profile"] = profile
    return _render_list(root, profile), False, None, None


def _tool_search_manuals(
    root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    query = str(arguments["query"])
    raw_source = arguments.get("source_id")
    source_id = (str(raw_source) or None) if raw_source is not None else None
    limit = int(arguments.get("limit", 10))
    attrs["kb.query"] = query
    attrs["kb.source_id"] = source_id
    hits = refs_mod.search_raw_texts(root, query, source_id=source_id, limit=limit)
    attrs["kb.hit_count"] = len(hits)
    if hits:
        attrs["kb.top_id"] = hits[0]["source_id"]
    return (
        json.dumps({"query": query, "hits": hits}, indent=2, ensure_ascii=True),
        False,
        None,
        None,
    )


def _tool_calculate(
    _root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    calc_name = str(arguments["calculator"])
    attrs["kb.calculator"] = calc_name
    if calc_name == "list":
        meta = {
            k: {
                "summary": v["summary"],
                "required": v["required"],
                "optional": v["optional"],
            }
            for k, v in sorted(calc_mod.CALCULATORS.items())
        }
        return json.dumps(meta, indent=2, ensure_ascii=True), False, None, None
    params = arguments.get("params") or {}
    if not isinstance(params, dict):
        msg = "params must be a JSON object."
        return msg, True, "TypeError", msg
    res = calc_mod.run_calculator(calc_name, params)
    attrs["kb.warning_count"] = len(res.get("warnings", []))
    return json.dumps(res, indent=2, ensure_ascii=True), False, None, None


def _tool_log_feedback(
    root: Path, arguments: dict[str, Any], attrs: dict[str, Any]
) -> tuple[str, bool, str | None, str | None]:
    verdict = str(arguments["verdict"])
    note = str(arguments["note"])
    raw_topic = arguments.get("topic_id")
    raw_query = arguments.get("query")
    topic_id = (str(raw_topic) or None) if raw_topic is not None else None
    query = (str(raw_query) or None) if raw_query is not None else None
    attrs["kb.feedback_verdict"] = verdict
    if topic_id is not None:
        attrs["kb.topic_id"] = topic_id
    if query is not None:
        attrs["kb.query"] = query
    entry = telemetry_mod.record_feedback(
        root,
        verdict=verdict,
        note=note,
        topic_id=topic_id,
        query=query,
        channel="mcp",
        background_otlp=True,
    )
    attrs["kb.feedback_id"] = entry["id"]
    return json.dumps(entry, indent=2, ensure_ascii=True), False, None, None


_TOOL_HANDLERS = {
    "engine_calibration_kb_bootstrap": _tool_bootstrap,
    "engine_calibration_kb_search_topics": _tool_search_topics,
    "engine_calibration_kb_get_topic": _tool_get_topic,
    "engine_calibration_kb_diagnose_symptom": _tool_diagnose_symptom,
    "engine_calibration_kb_trace_impact": _tool_trace_impact,
    "engine_calibration_kb_find_causal_path": _tool_find_causal_path,
    "engine_calibration_kb_list_domains": _tool_list_domains,
    "engine_calibration_kb_search_manuals": _tool_search_manuals,
    "engine_calibration_kb_calculate": _tool_calculate,
    "engine_calibration_kb_log_feedback": _tool_log_feedback,
}


def dispatch_tool(root: Path, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
    start_ns = time.time_ns()
    attrs: dict[str, Any] = {}
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        text = f"Unknown tool: {name}"
        is_error = True
        err_type: str | None = "UnknownTool"
        err_msg: str | None = text
    else:
        try:
            text, is_error, err_type, err_msg = handler(root, arguments, attrs)
        except (KeyError, ValueError, TypeError, OSError, RuntimeError, sqlite3.Error) as exc:
            text = f"Error executing {name}: {exc}"
            is_error = True
            err_type = type(exc).__name__
            err_msg = str(exc)

    attrs["kb.response_bytes"] = len(text.encode("utf-8"))
    telemetry_mod.record_event(
        root,
        tool_name=name,
        channel="mcp",
        start_ns=start_ns,
        is_error=is_error,
        error_type=err_type,
        error_message=err_msg,
        attributes=attrs,
        background_otlp=True,
    )
    return text, is_error


def read_resource(root: Path, uri: str) -> dict[str, Any]:
    if uri == "engine-calibration-kb://bootstrap/all":
        return {
            "uri": uri,
            "mimeType": "text/markdown",
            "text": kb.assemble_bootstrap(root, "all"),
        }
    if uri == "engine-calibration-kb://graph/report":
        report_path = root / "build" / "GRAPH_REPORT.md"
        if not report_path.exists():
            kb.write_compiled_artifacts(root)
        return {
            "uri": uri,
            "mimeType": "text/markdown",
            "text": report_path.read_text(encoding="utf-8"),
        }
    if uri == "engine-calibration-kb://domains":
        tree_path = root / "build" / "tree.json"
        if not tree_path.exists():
            kb.write_compiled_artifacts(root)
        return {
            "uri": uri,
            "mimeType": "application/json",
            "text": tree_path.read_text(encoding="utf-8"),
        }
    raise KeyError(f"Unknown resource URI: {uri}")


def _handle_initialize(req_id: object, params: dict[str, Any]) -> dict[str, Any]:
    client_ver = params.get("protocolVersion")
    proto = str(client_ver) if isinstance(client_ver, str) and client_ver else PROTOCOL_VERSION
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "protocolVersion": proto,
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": SERVER_INSTRUCTIONS,
        },
    }


def _handle_tools_call(req_id: object, params: dict[str, Any], root: Path) -> dict[str, Any]:
    tool_name = str(params.get("name", ""))
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Tool arguments must be an object"},
        }
    text, is_error = dispatch_tool(root, tool_name, arguments)
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": text}],
            "isError": is_error,
        },
    }


def _handle_resources_read(req_id: object, params: dict[str, Any], root: Path) -> dict[str, Any]:
    uri = str(params.get("uri", ""))
    start_ns = time.time_ns()
    try:
        item = read_resource(root, uri)
    except KeyError as exc:
        telemetry_mod.record_event(
            root,
            tool_name="resources/read",
            operation="read_resource",
            channel="mcp",
            start_ns=start_ns,
            is_error=True,
            error_type="KeyError",
            error_message=str(exc),
            attributes={"kb.resource_uri": uri},
            background_otlp=True,
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": str(exc)},
        }
    telemetry_mod.record_event(
        root,
        tool_name="resources/read",
        operation="read_resource",
        channel="mcp",
        start_ns=start_ns,
        attributes={
            "kb.resource_uri": uri,
            "kb.response_bytes": len(str(item.get("text", "")).encode("utf-8")),
        },
        background_otlp=True,
    )
    return {"jsonrpc": "2.0", "id": req_id, "result": {"contents": [item]}}


def handle_request(msg: dict[str, Any], root: Path) -> dict[str, Any] | None:
    """Process a JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if not isinstance(method, str):
        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32600, "message": "Invalid Request"},
        }

    # Notifications (no id) require no response
    if req_id is None:
        return None

    if method == "initialize":
        resp = _handle_initialize(req_id, params)
    elif method == "ping":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {}}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    elif method == "tools/call":
        resp = _handle_tools_call(req_id, params, root)
    elif method == "resources/list":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"resources": MCP_RESOURCES}}
    elif method == "resources/read":
        resp = _handle_resources_read(req_id, params, root)
    else:
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    return resp


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read one JSON-RPC message; returns (parsed_dict_or_None, framing_mode)."""
    while True:
        raw_line = stream.readline()
        if not raw_line:
            return None, "jsonl"
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "jsonl"


def _write_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(root: Path) -> int:
    in_stream = sys.stdin.buffer
    out_stream = sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_message(in_stream)
        except (OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            _write_message(out_stream, err, "jsonl")
            continue
        if msg is None:
            break
        resp = handle_request(msg, root)
        if resp is not None:
            _write_message(out_stream, resp, framing)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local MCP stdio server for engine-calibration-kb")
    parser.add_argument("--root", type=Path, default=None, help="Override KB repository root path")
    args = parser.parse_args(argv)
    root = args.root.resolve() if args.root else kb.default_repo_root()
    return serve_stdio(root)


if __name__ == "__main__":
    raise SystemExit(main())
