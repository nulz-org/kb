<div align="center">

<img src="docs/assets/logo.svg" width="96" alt="nulz kb logo" />

# nulz kb

**Zero-dependency, graph-compiled internal combustion engine & ECU calibration knowledge base with FTS5+PageRank search, symptom diagnosis, engineering calculators, and a local MCP server.**
Give engineers and AI agents fast, deterministic, physics-grounded lookup across SI, diesel, hybrid, alternative-fuel, motorsport, and OEM/standalone ECU calibration.

</div>

**Contents:** [At a glance](#at-a-glance) | [Features](#features) | [Quick start](#quick-start) | [Local MCP server & agent integration](#local-mcp-server--agent-integration) | [Usage telemetry & OpenTelemetry export](#usage-telemetry--opentelemetry-export) | [Repository map](#repository-map) | [Running tests](#running-tests) | [Support](#support) | [License](#license)

## At a glance

```text
Problem  ICE calibration physics, control-loop coupling, OEM strategies, and diagnostic
         symptom trees are scattered across dense textbooks and vendor manuals, forcing
         engineers and AI agents to guess or load huge unverified contexts.

nulz     Compiles typed Markdown topic cards into a deterministic knowledge graph with
         FTS5 BM25 + Personalized PageRank search, causal impact and path tracing,
         symptom diagnosis, verified calculators, and a local stdio MCP server using
         only Python 3.11+ standard library.

Setup    Clone the repository and run `python3 tools/kb.py build` and
         `python3 tools/kb.py bootstrap --profile si`, or attach `tools/mcp_server.py`
         directly to any MCP-compatible client.
```

## Features

| | |
| --- | --- |
| **Compact agent bootstrap** | Profile-scoped Layer 0 startup context (`bootstrap/`: core invariants, ECU taxonomy, quickref formulas, and `si`, `diesel`, `hev`, `alt-fuel`, `motorsport` overlays) sized to fit tight agent budgets |
| **FTS5 + PageRank search** | Local SQLite FTS5 BM25 combined with Personalized PageRank (PPR) over the compiled typed graph, returning direct hits plus 1-2 hop causal neighbors |
| **Layered topic reading** | Inspect domain-grouped Markdown cards (`topics/`) at `L0` (1-line summary), `L1` (invariants, equations, typed edges), or `L2` (full technical article) |
| **Causal impact & path tracing** | Trace downstream physical and procedural side effects (`impact`) and shortest causal or calibration-order paths (`path`) between subsystems |
| **Symptom diagnosis** | Reverse-trace drivability and datalog symptoms (`diagnose`) to ranked root causes and verification checks |
| **Engineering calculators** | Physics-grounded calculators (`tools/calc.py`) for Draper knock frequency, injector sizing / KRKTE, ethanol / E85 blends, air mass, turbo matching, diesel EOI, MAF scaling, and BMEP |
| **Zero-dependency MCP server** | Standard JSON-RPC 2.0 stdio MCP server (`tools/mcp_server.py`) exposing tools and resources with zero external Python packages |
| **Reference cache & OTel telemetry** | Reproducible reference fetcher/extractor (`sources.lock.toml`) plus local JSONL effectiveness analytics and optional OTLP/HTTP trace, metric, and log export |

## Quick start

```bash
# Build compiled graph, report, tree, and local FTS5 index
python3 tools/kb.py build

# Validate schema, provenance, DAG acyclicity, typography, sign gates, budgets, and build freshness
python3 tools/kb.py check

# Run retrieval, symptom diagnosis, impact, and causal path regression benchmarks
python3 tools/kb.py bench

# Print startup context for an agent (profiles: all, si, diesel, hev, alt-fuel, motorsport)
python3 tools/kb.py bootstrap --profile si

# Search using FTS5 BM25 + graph Personalized PageRank (returns direct hits + 1-2 hop neighbors)
python3 tools/kb.py search "wall wetting tip-in lean"

# Read a topic at L0 (1 line), L1 (invariants + equations + edges), or L2 (full article)
python3 tools/kb.py show <topic_id> --level l1

# Trace what physically or procedurally changes when modifying a parameter/subsystem
python3 tools/kb.py impact <topic_id>

# Find the shortest causal/dependency path between two concepts
python3 tools/kb.py path <from_id> <to_id>

# Reverse-trace root causes for a drivability or datalog symptom
python3 tools/kb.py diagnose "lean spike"

# Run verified engineering calculators (list all or compute specific metrics)
python3 tools/kb.py calc list
python3 tools/kb.py calc knock_freq --bore-mm 85
python3 tools/kb.py calc ethanol --e-pct 85 --base-pct 0
python3 tools/kb.py calc injector --rated-cc-min 440 --disp-l 2.0 --cylinders 4
python3 tools/kb.py calc diesel_eoi --rpm 4000 --duration-us 1200 --soi-btdc 14 --iq-mg 65 --air-mg-stroke 1150

# List domains, coverage, or source provenance
python3 tools/kb.py list
python3 tools/kb.py sources

# Inspect local usage telemetry, effectiveness signals, and KB improvement gaps
python3 tools/kb.py stats
python3 tools/kb.py stats --days 30 --gaps

# Record, list, and resolve explicit KB quality feedback
python3 tools/kb.py feedback add --verdict missing --query "x-tau" --note "Add typical tau vs ECT range"
python3 tools/kb.py feedback list --status open
python3 tools/kb.py feedback resolve <fb_id> --note "Updated topic card"

# Manage local raw/ reference cache (gitignored) and sources.lock.toml (tracked)
python3 tools/kb.py refs status
python3 tools/kb.py refs coverage
python3 tools/kb.py refs verify
python3 tools/kb.py refs fetch
python3 tools/kb.py refs search "wall wetting"
python3 tools/kb.py refs probe "https://www.ecumaster.com/user-manuals/"
```

For portal-gated racing ECU software (`motec_manuals`, `haltech_manuals`, `emtron_manuals`, `syvecs_manuals`) or local textbooks (`reference-book`), drop downloaded `.exe`/`.msi`/`.zip`/`.chm`/`.pdf` files into `raw/local/<source_id>/` and run `python3 tools/kb.py refs fetch --id <source_id>` -- the extractor recursively unpacks nested archives/CHMs and extracts plain text into `raw/_text/<source_id>/`.

## Local MCP server & agent integration

`tools/mcp_server.py` exposes the entire knowledge base over standard MCP JSON-RPC 2.0 stdio with zero external dependencies:

- **Tools:** `engine_calibration_kb_bootstrap`, `engine_calibration_kb_search_topics`, `engine_calibration_kb_get_topic`, `engine_calibration_kb_diagnose_symptom`, `engine_calibration_kb_trace_impact`, `engine_calibration_kb_find_causal_path`, `engine_calibration_kb_list_domains`, `engine_calibration_kb_search_manuals`, `engine_calibration_kb_calculate`, `engine_calibration_kb_log_feedback`.
- **Resources:** `engine-calibration-kb://bootstrap/all`, `engine-calibration-kb://graph/report`, `engine-calibration-kb://domains`.

Example MCP client configuration (`mcpServers`; point `command` at a Python 3.11+ binary):

```json
{
  "mcpServers": {
    "engine-calibration-kb": {
      "command": "python3",
      "args": ["/path/to/kb/tools/mcp_server.py"]
    }
  }
}
```

When using the CLI directly instead of MCP, instruct the agent at the start of a calibration task to:

1. Run `python3 /path/to/kb/tools/kb.py bootstrap --profile <profile>` to load core invariants, taxonomy, formulas, and the graph map.
2. Use `search`, `diagnose`, `show --level l1`, `impact`, and `path` to pull only the exact nodes needed instead of loading the entire repository.
3. Escalate to `show --level l2` or `refs search` only for the specific topics and primary references relevant to the active decision.

## Usage telemetry & OpenTelemetry export

Both the MCP server and CLI query commands record lightweight, fail-silent usage events to local `logs/usage.jsonl` (gitignored) using OpenTelemetry GenAI Semantic Conventions (`gen_ai.operation.name`, `gen_ai.tool.name`, `duration_ms`, `error.type`) plus KB-specific signals (`kb.channel`, `kb.hit_count`, `kb.top_id`, `kb.top_score`, `kb.level`, `kb.path_mode`, `kb.calculator`). Explicit outcome feedback (`helpful`, `partial`, `missing`, `inaccurate`) is logged append-only to `logs/feedback.jsonl` via `kb.py feedback` or MCP `engine_calibration_kb_log_feedback`.

- Analyze effectiveness and detect zero-hit queries, weak search scores, `KB -> manual` fallbacks, query reformulation loops, abandoned top-1 hits, unreachable graph paths, `L1 -> L2` escalations, tool errors, and open feedback items:
  ```bash
  python3 tools/kb.py stats
  python3 tools/kb.py stats --days 30 --gaps
  ```
- Export standard OTLP/HTTP JSON traces (`/v1/traces`), Prometheus-compatible cumulative metrics (`/v1/metrics`: `kb_tool_calls`, `kb_tool_duration`, `kb_search_zero_hits`, `kb_feedback`), and feedback logs (`/v1/logs`) to any OpenTelemetry Collector (Grafana `otel-lgtm`, Tempo/Prometheus/Loki, Jaeger, Arize/Phoenix) with zero extra dependencies by setting standard OTel environment variables:
  - `OTEL_EXPORTER_OTLP_ENDPOINT` (e.g., `http://127.0.0.1:4318`) or per-signal `OTEL_EXPORTER_OTLP_{TRACES,METRICS,LOGS}_ENDPOINT`
  - `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES`, and optional W3C `TRACEPARENT`
- Disable local and OTLP telemetry completely with `ENGINE_KB_TELEMETRY=0`, or redirect log files with `ENGINE_KB_TELEMETRY_PATH` / `ENGINE_KB_FEEDBACK_PATH`.

## Repository map

| Path | Contents |
| --- | --- |
| [`bootstrap/`](bootstrap/) | Layer 0 hand-curated startup context (`00-core-invariants.md`, `01-ecu-taxonomy.md`, `02-formulas-quickref.md`) and domain `profiles/` |
| [`topics/`](topics/) | Layer 1 domain-grouped Markdown calibration cards, symptom guides, and ECU platform references |
| [`build/`](build/) | Compiled deterministic outputs (`graph.json`, `GRAPH_REPORT.md`, `tree.json`) and local gitignored SQLite FTS5 index |
| [`tools/`](tools/) | Zero-dependency CLI (`kb.py`), physics calculators (`calc.py`), stdio MCP server (`mcp_server.py`), OTel telemetry (`telemetry.py`), and reference engine (`refs.py`) |
| [`bench/`](bench/) | Regression benchmark suite (`queries.toml`) for search, symptom diagnosis, impact, and causal paths |
| [`tests/`](tests/) | Unit, graph integrity, MCP protocol, and benchmark test suites (`test_kb.py`) |
| [`docs/`](docs/) | Visual identity assets (`assets/logo.svg`) |
| [`SCHEMA.md`](SCHEMA.md) | Frontmatter, typed-edge ontology, and L1/L2 authoring contract (paired with `domains.toml`, `sources.toml`, `sources.lock.toml`) |

## Running tests

```bash
python3 -m unittest discover -s tests -v
```

## Support

`nulz kb` is developed and maintained independently. If this knowledge base or its calculators help your calibration work, you can support ongoing development at [nulz.org/support](https://nulz.org/support/?from=kb).

## License

This project is available under the [MIT License](LICENSE):

- **You can** use, copy, modify, merge, publish, distribute, sublicense, and
  sell copies of the software and knowledge base content.
- **You must** include the copyright notice and [LICENSE](LICENSE) text in all
  copies or substantial portions of the repository.

Third-party reference materials cached locally under `raw/` (gitignored) remain
subject to their respective publishers' licenses.

> Copyright (c) 2026 Ivan Rudoy
