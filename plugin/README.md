# nulz.kb - Engine Calibration Knowledge Base

`nulz studio` plugin (`nulz.kb`) exposing the `engine-calibration-kb` knowledge
base and calculators to the embedded AI assistant as a read-only MCP server.

## MCP tools

- `engine_calibration_kb_bootstrap`
- `engine_calibration_kb_search_topics`
- `engine_calibration_kb_get_topic`
- `engine_calibration_kb_diagnose_symptom`
- `engine_calibration_kb_trace_impact`
- `engine_calibration_kb_find_causal_path`
- `engine_calibration_kb_list_domains`
- `engine_calibration_kb_calculate`

## Local build

```bash
make plugin-build
make plugin-verify
```
