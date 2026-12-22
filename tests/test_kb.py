"""Unit and integration tests for engine-calibration-kb CLI and graph engine."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

# Keep test runs from writing to the repository's live logs/usage.jsonl;
# TelemetryTests explicitly enables telemetry with isolated temporary paths.
os.environ.setdefault("ENGINE_KB_TELEMETRY", "0")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import calc
import kb
import mcp_server
import refs
import telemetry


def _write_fixture_kb(root: Path) -> None:
    shutil.copy(REPO_ROOT / "domains.toml", root / "domains.toml")
    shutil.copy(REPO_ROOT / "sources.toml", root / "sources.toml")
    shutil.copytree(REPO_ROOT / "bootstrap", root / "bootstrap")

    files = {
        "topics/03-airflow-load/ve-airflow-model.md": """+++
id = "ve_airflow_model"
title = "Speed Density & Volumetric Efficiency Model"
domain = "03-airflow-load"
kind = "model"
profiles = ["si", "motorsport"]
ecu_families = ["standalone", "gm_vve"]
keywords = ["speed density", "ve", "volumetric efficiency", "map", "charge temp"]
sources = ["ms3_tunerstudio_ref", "mit_261_ocw"]
updated = "2026-12-03"
summary_l0 = "Estimates trapped cylinder air mass from MAP, charge temp, displacement, and VE."
+++

## L1: Core Invariants & Equations
- `m_air = (P_map * V_cyl * VE) / (R_air * T_charge)`

## Physical Principle & Equations
Detailed airflow physics.
""",
        "topics/04-fueling-si/wall-wetting.md": """+++
id = "wall_wetting_film"
title = "Wall-Wetting Fuel Film (X-tau)"
domain = "04-fueling-si"
kind = "model"
profiles = ["si", "alt-fuel"]
ecu_families = ["standalone", "bosch_motronic"]
keywords = ["wall wetting", "x-tau", "eae", "transient", "tip-in"]
sources = ["guzzella_onder_ice", "ms3_tunerstudio_ref"]
updated = "2026-12-03"
summary_l0 = "Compensates runner liquid film deposition and evaporation on throttle transients."

[[edges]]
type = "depends_on"
target = "ve_airflow_model"
note = "Steady-state VE must be accurate before calibrating transient film adders."

[[edges]]
type = "causes_symptom"
target = "symptom_tip_in_lean"
note = "Insufficient X-tau film compensation produces a lean spike on rapid throttle opening."
+++

## L1: Core Invariants & Equations
- `dm_film/dt = X * m_dot_inj - m_film / tau`

## Calibration Procedure & Dependencies
Tune steady-state airflow first, then log sharp throttle stabs.
""",
        "topics/06-valvetrain-vvt-vvl/vvt-phasing.md": """+++
id = "vvt_cam_phasing"
title = "Variable Valve Timing (VVT)"
domain = "06-valvetrain-vvt-vvl"
kind = "control"
profiles = ["si", "hev", "motorsport"]
ecu_families = ["standalone", "hitachi_nissan", "ford_hdfx"]
keywords = ["vvt", "vct", "avcs", "overlap", "internal egr"]
sources = ["maxxecu_webhelp", "cobb_accesstuner_docs"]
updated = "2026-12-03"
summary_l0 = "Controls intake and exhaust camshaft phasing to shape VE, overlap, and internal EGR."

[[edges]]
type = "affects"
target = "ve_airflow_model"
note = "Changing cam overlap alters trapped cylinder air mass."
+++

## L1: Core Invariants & Equations
- Lock VVT during base VE sweep; re-verify VE and knock limit after optimizing cam targets.

## ECU Implementation Patterns
Closed-loop OCV PWM PID tracks target cam angle vs RPM and load.
""",
        "topics/15-methodology-safety/symptom-tip-in-lean.md": """+++
id = "symptom_tip_in_lean"
title = "Tip-In Lean Spike / Hesitation"
domain = "15-methodology-safety"
kind = "symptom"
profiles = ["si", "alt-fuel"]
ecu_families = ["all"]
keywords = ["tip-in", "lean spike", "hesitation", "stumble", "bog"]
sources = ["banish_engine_mgmt", "ms3_setting_up"]
updated = "2026-12-03"
summary_l0 = "Sharp lean lambda excursion and torque stumble right after rapid throttle opening."
+++

## L1: Core Invariants & Equations
- Verify steady-state lambda and fuel pressure stability before adjusting transient enrichment.

## Observable Datalog Signatures
Lambda spikes lean within 50-200 ms of positive dTPS.
""",
    }
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


class RealRepoTests(unittest.TestCase):
    def test_real_repo_passes_check(self) -> None:
        errors = kb.check_kb(REPO_ROOT, require_fresh_build=True)
        self.assertEqual(errors, [], f"Repo check failed: {errors}")

    def test_real_repo_passes_bench(self) -> None:
        res = kb.run_bench(REPO_ROOT)
        self.assertTrue(res["passed"], f"Bench failed: {res['failures']}")
        self.assertEqual(res["search"]["top1"], res["search"]["total"])
        self.assertEqual(res["diagnose"]["passed"], res["diagnose"]["total"])

    def test_bootstrap_profiles_within_budget(self) -> None:
        for prof in ("all", *kb.VALID_PROFILES):
            text = kb.assemble_bootstrap(REPO_ROOT, prof)
            size = len(text.encode("utf-8"))
            budget = (
                kb.BOOTSTRAP_ALL_BUDGET_BYTES if prof == "all" else kb.BOOTSTRAP_SINGLE_BUDGET_BYTES
            )
            self.assertLessEqual(size, budget, f"Profile {prof} exceeded budget: {size} > {budget}")
            self.assertIn("Core Calibration Invariants", text)
            self.assertIn("Routing Map & CLI Quick Commands", text)


class GraphEngineTests(unittest.TestCase):
    def test_build_search_impact_path_and_diagnose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture_kb(root)

            graph_obj = kb.write_compiled_artifacts(root)
            self.assertEqual(kb.check_kb(root, require_fresh_build=True), [])
            self.assertEqual(graph_obj["stats"]["topics"], 4)
            self.assertEqual(graph_obj["stats"]["edges"], 3)
            self.assertTrue(graph_obj["stats"]["depends_on_acyclic"])

            # Topological order: ve_airflow_model must precede wall_wetting_film
            topo = graph_obj["topological_calibration_order"]
            self.assertLess(topo.index("ve_airflow_model"), topo.index("wall_wetting_film"))

            # Search with FTS5 + PPR expansion
            res = kb.search_kb(root, "wall wetting", profile="si")
            direct_ids = [d["id"] for d in res["direct"]]
            expanded_ids = [e["id"] for e in res["expanded"]]
            self.assertIn("wall_wetting_film", direct_ids)
            self.assertTrue(
                "ve_airflow_model" in expanded_ids or "symptom_tip_in_lean" in expanded_ids
            )

            # Impact chain: vvt_cam_phasing -> ve_airflow_model -> wall_wetting_film -> symptom
            imp = kb.trace_impact(root, "vvt_cam_phasing", max_depth=3)
            impacted_ids = [i["id"] for i in imp["impacted"]]
            self.assertEqual(impacted_ids[0], "ve_airflow_model")
            self.assertIn("wall_wetting_film", impacted_ids)
            self.assertIn("symptom_tip_in_lean", impacted_ids)

            # Path from vvt_cam_phasing to symptom_tip_in_lean (mixed direction)
            pth = kb.find_path(root, "vvt_cam_phasing", "symptom_tip_in_lean")
            self.assertIn(pth["mode"], ("directed", "undirected"))
            self.assertEqual(len(pth["steps"]), 3)

            # Reverse symptom diagnosis
            diag = kb.diagnose_symptom(root, "lean spike")
            self.assertEqual(len(diag["matches"]), 1)
            self.assertEqual(diag["matches"][0]["symptom_id"], "symptom_tip_in_lean")
            causes = diag["matches"][0]["causes"]
            self.assertEqual([c["id"] for c in causes], ["wall_wetting_film"])
            self.assertEqual(causes[0]["verify_first"][0]["id"], "ve_airflow_model")

    def test_check_catches_depends_on_cycle_and_dangling_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture_kb(root)

            # Inject a cycle: ve_airflow_model depends_on wall_wetting_film
            ve_path = root / "topics/03-airflow-load/ve-airflow-model.md"
            text = ve_path.read_text(encoding="utf-8")
            cycle_edge = (
                '\n[[edges]]\ntype = "depends_on"\ntarget = "wall_wetting_film"\n'
                'note = "Intentional cycle for test."\n'
                '\n[[edges]]\ntype = "related_to"\ntarget = "nonexistent_node"\n'
                'note = "Dangling edge test."\n+++'
            )
            ve_path.write_text(text.replace("\n+++", cycle_edge, 1), encoding="utf-8")

            errors = kb.check_kb(root, require_fresh_build=False)
            joined = "\n".join(errors)
            self.assertIn("depends_on cycle detected", joined)
            self.assertIn("dangling edge target 'nonexistent_node'", joined)

    def test_check_catches_quality_and_sign_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture_kb(root)

            # Inject duplicate edge, invalid ecu_family, and double-negative ATDC sign error
            ww_path = root / "topics/04-fueling-si/wall-wetting.md"
            text = ww_path.read_text(encoding="utf-8")
            text = text.replace(
                'ecu_families = ["standalone", "bosch_motronic"]', 'ecu_families = ["bogus_tool"]'
            )
            dup_edge = (
                '\n[[edges]]\ntype = "depends_on"\ntarget = "ve_airflow_model"\n'
                'note = "Duplicate edge test."\n+++'
            )
            text = text.replace("\n+++", dup_edge, 1)
            text += "\nRetard spark to -15 deg ATDC.\n"
            ww_path.write_text(text, encoding="utf-8")

            errors = kb.check_kb(root, require_fresh_build=False)
            joined = "\n".join(errors)
            self.assertIn("invalid or empty ecu_families", joined)
            self.assertIn(
                "duplicate edge wall_wetting_film --[depends_on]--> ve_airflow_model", joined
            )
            self.assertIn("double-negative ATDC angle '-15 deg ATDC'", joined)


class RefsManagerTests(unittest.TestCase):
    def test_html_to_text_and_lockfile_roundtrip(self) -> None:
        html = (
            "<html><head><style>body{color:red}</style><script>alert(1)</script></head>"
            "<body><nav>Menu</nav><h1>Wall Wetting</h1>"
            "<p>Film mass balance X and tau.</p></body></html>"
        )
        txt = refs.html_to_text(html)
        self.assertIn("# Wall Wetting", txt)
        self.assertIn("Film mass balance X and tau.", txt)
        self.assertNotIn("alert(1)", txt)
        self.assertNotIn("Menu", txt)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample_lock = {
                "ms3_tunerstudio_ref": {
                    "fetch_type": "pdf",
                    "status": "fetched",
                    "fetched_at": "2026-12-03T00:00:00Z",
                    "raw_files": 1,
                    "text_files": 1,
                    "text_bytes": 12345,
                    "sha256": "abc123",
                    "urls": ["https://example.com/a.pdf"],
                }
            }
            refs.save_lockfile(root, sample_lock)
            reloaded = refs.load_lockfile(root)
            self.assertEqual(reloaded["ms3_tunerstudio_ref"]["sha256"], "abc123")
            self.assertEqual(reloaded["ms3_tunerstudio_ref"]["urls"], ["https://example.com/a.pdf"])

    def test_manual_local_extraction_status_and_raw_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_dir = root / "raw" / "local" / "heywood_ice_fundamentals"
            local_dir.mkdir(parents=True)
            (local_dir / "ch9-knock.md").write_text(
                "# Knock\nAutoignition of end-gas ahead of flame front.\n",
                encoding="utf-8",
            )
            sources = {
                "heywood_ice_fundamentals": {
                    "access": "reference-book",
                    "fetch_type": "manual-local",
                    "url": "https://example.com/",
                }
            }
            entry = refs.fetch_source(
                root, "heywood_ice_fundamentals", sources["heywood_ice_fundamentals"]
            )
            self.assertEqual(entry["status"], "local-present")
            self.assertEqual(entry["text_files"], 1)
            refs.save_lockfile(root, {"heywood_ice_fundamentals": entry})

            st = refs.refs_status(root, sources)
            self.assertEqual(st[0]["cache_state"], "local-present")

            hits = refs.search_raw_texts(root, "autoignition end-gas")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["source_id"], "heywood_ice_fundamentals")
            self.assertEqual(hits[0]["line"], 2)

    def test_check_validates_citations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture_kb(root)
            ve_path = root / "topics/03-airflow-load/ve-airflow-model.md"
            text = ve_path.read_text(encoding="utf-8")
            bad_cit = (
                '\n[[citations]]\nsource = "nonexistent_src"\nsection = "Ch 1"\nfact = "Test"\n+++'
            )
            ve_path.write_text(text.replace("\n+++", bad_cit, 1), encoding="utf-8")
            errors = kb.check_kb(root, require_fresh_build=False)
            self.assertTrue(
                any("citation references unknown source 'nonexistent_src'" in e for e in errors)
            )

    def test_refs_coverage_and_zip_extraction(self) -> None:
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_dir = root / "raw" / "local" / "sample_ecu"
            local_dir.mkdir(parents=True)
            zpath = local_dir / "help_bundle.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr(
                    "docs/knock.html",
                    "<html><body><h1>Knock Windowing</h1><p>"
                    + ("Bandpass filter calibration details. " * 4)
                    + "</p></body></html>",
                )
            sources = {
                "sample_ecu": {
                    "access": "open-pdf",
                    "fetch_type": "manual-local",
                    "domains": ["05-ignition-knock"],
                    "url": "https://example.com/",
                }
            }
            entry = refs.fetch_source(root, "sample_ecu", sources["sample_ecu"])
            self.assertEqual(entry["status"], "local-present")
            self.assertEqual(entry["text_files"], 1)
            refs.save_lockfile(root, {"sample_ecu": entry})

            domains = [
                {
                    "id": "05-ignition-knock",
                    "title": "Knock",
                    "profiles": ["si"],
                    "summary": "Knock",
                }
            ]
            cov = refs.refs_coverage(root, domains, sources)
            self.assertEqual(cov[0]["cached_sources"], 1)
            self.assertEqual(cov[0]["text_files"], 1)
            hits = refs.search_raw_texts(root, "bandpass filter")
            self.assertEqual(len(hits), 1)

    def test_garbled_pdf_text_detector(self) -> None:
        clean = (
            "Internal combustion engine control calibration torque model lambda spark timing. " * 60
        )
        garbled = (
            "?V ?E@.'[.+ !E+ $_TE.+M =. T.V_B[?E; .bI!EV?GE G3 [=. ;!V ?V _V.+ [G [_TE [=. " * 60
        )
        self.assertFalse(refs._is_garbled_pdf_text(clean))
        self.assertTrue(refs._is_garbled_pdf_text(garbled))


class McpServerTests(unittest.TestCase):
    def test_mcp_protocol_and_tools_roundtrip(self) -> None:
        init_resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            },
            REPO_ROOT,
        )
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "engine-calibration-kb")
        self.assertIn("engine_calibration_kb_bootstrap", init_resp["result"]["instructions"])
        self.assertIn("engine_calibration_kb_calculate", init_resp["result"]["instructions"])

        # Notification returns None
        self.assertIsNone(
            mcp_server.handle_request(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}, REPO_ROOT
            )
        )

        tools_resp = mcp_server.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, REPO_ROOT
        )
        assert tools_resp is not None
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertIn("engine_calibration_kb_bootstrap", tool_names)
        self.assertIn("engine_calibration_kb_search_topics", tool_names)
        self.assertIn("engine_calibration_kb_diagnose_symptom", tool_names)
        self.assertIn("engine_calibration_kb_search_manuals", tool_names)
        self.assertIn("engine_calibration_kb_calculate", tool_names)
        self.assertIn("engine_calibration_kb_log_feedback", tool_names)

        # Call engine_calibration_kb_calculate via JSON-RPC
        calc_resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 25,
                "method": "tools/call",
                "params": {
                    "name": "engine_calibration_kb_calculate",
                    "arguments": {"calculator": "knock_freq", "params": {"bore_mm": 85.0}},
                },
            },
            REPO_ROOT,
        )
        assert calc_resp is not None
        self.assertFalse(calc_resp["result"]["isError"])
        self.assertIn("mode_1_circumferential_khz", calc_resp["result"]["content"][0]["text"])

        # Call search and diagnose via JSON-RPC
        search_resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "engine_calibration_kb_search_topics",
                    "arguments": {"query": "Bosch MG1 Aurix GPF", "limit": 3},
                },
            },
            REPO_ROOT,
        )
        assert search_resp is not None
        self.assertFalse(search_resp["result"]["isError"])
        self.assertIn("platform_bosch_mg1_md1_modern", search_resp["result"]["content"][0]["text"])

        diag_resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "engine_calibration_kb_diagnose_symptom",
                    "arguments": {"symptom": "GDI HPFP rail pressure drop P0087"},
                },
            },
            REPO_ROOT,
        )
        assert diag_resp is not None
        self.assertFalse(diag_resp["result"]["isError"])
        self.assertIn(
            "symptom_gdi_hpfp_rail_pressure_drop", diag_resp["result"]["content"][0]["text"]
        )

        res_resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "resources/read",
                "params": {"uri": "engine-calibration-kb://graph/report"},
            },
            REPO_ROOT,
        )
        assert res_resp is not None
        self.assertIn("Knowledge Graph Report", res_resp["result"]["contents"][0]["text"])

    def test_mcp_stdio_subprocess(self) -> None:
        import json
        import subprocess

        req = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}) + "\n"
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "mcp_server.py")],
            input=req,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        reply = json.loads(proc.stdout.strip())
        self.assertEqual(reply["id"], 10)
        self.assertEqual(reply["result"], {})


class CalculatorTests(unittest.TestCase):
    def test_knock_freq_and_ethanol_and_injector(self) -> None:
        kf = calc.run_calculator("knock_freq", {"bore_mm": 85.0})
        self.assertAlmostEqual(kf["results"]["mode_1_circumferential_khz"], 6.74, places=1)
        self.assertGreater(kf["results"]["mode_2_khz"], 11.0)

        eth = calc.run_calculator("ethanol", {"e_pct": 85.0, "base_pct": 0.0})
        self.assertAlmostEqual(eth["results"]["afr_stoich"], 9.81, places=1)
        self.assertAlmostEqual(eth["results"]["mass_flow_delta_pct_vs_base"], 49.8, delta=0.5)
        self.assertAlmostEqual(eth["results"]["vol_flow_delta_pct_vs_base"], 42.6, delta=0.5)

        inj = calc.run_calculator(
            "injector",
            {
                "rated_cc_min": 440.0,
                "dp_rated_bar": 3.0,
                "dp_actual_bar": 3.0,
                "disp_l": 2.0,
                "cylinders": 4,
                "rpm": 6500.0,
                "fuel_mg_stroke": 90.0,
                "dead_time_ms": 1.0,
            },
        )
        self.assertAlmostEqual(inj["results"]["bosch_krkte_ms_per_pct"], 0.0805, places=3)
        self.assertGreater(inj["results"]["idc_pct"], 90.0)
        self.assertTrue(any("90%" in w for w in inj["warnings"]))

    def test_air_mass_turbo_diesel_maf_and_torque(self) -> None:
        sd = calc.run_calculator(
            "air_mass",
            {
                "cylinders": 6,
                "disp_l": 2.5,
                "map_kpa": 100.0,
                "ve": 0.95,
                "iat_c": 25.0,
                "rpm": 6000.0,
            },
        )
        maf = calc.run_calculator(
            "air_mass",
            {"cylinders": 6, "disp_l": 2.5, "maf_g_s": sd["results"]["maf_g_s"], "rpm": 6000.0},
        )
        self.assertAlmostEqual(
            sd["results"]["air_mass_mg_stroke"], maf["results"]["air_mass_mg_stroke"], delta=0.5
        )

        tb = calc.run_calculator("turbo", {"map_kpa": 220.0, "maf_g_s": 250.0})
        self.assertGreater(tb["results"]["pressure_ratio"], 2.2)
        self.assertLess(tb["results"]["t_ic_out_c"], tb["results"]["t_comp_out_c"])
        self.assertGreater(tb["results"]["compressor_power_kw"], 10.0)

        eoi = calc.run_calculator(
            "diesel_eoi",
            {
                "rpm": 4000.0,
                "duration_us": 1500.0,
                "soi_btdc": 8.0,
                "iq_mg": 70.0,
                "air_mg_stroke": 1050.0,
            },
        )
        self.assertAlmostEqual(eoi["results"]["duration_deg"], 36.0, places=2)
        self.assertAlmostEqual(eoi["results"]["eoi_atdc_deg"], 28.0, places=2)
        self.assertEqual(eoi["results"]["eoi_status"], "high_egt_soot_risk")
        self.assertTrue(any("smoke" in w.lower() for w in eoi["warnings"]))

        ms = calc.run_calculator(
            "maf_scale", {"d_old_mm": 70.0, "d_new_mm": 80.0, "maf_old_g_s": 100.0}
        )
        self.assertAlmostEqual(ms["results"]["area_multiplier"], (80.0 / 70.0) ** 2, places=3)

        tp = calc.run_calculator("torque_power", {"rpm": 4000.0, "torque_nm": 300.0, "disp_l": 2.0})
        self.assertAlmostEqual(tp["results"]["bmep_bar"], 18.85, places=1)
        self.assertAlmostEqual(tp["results"]["power_kw"], 125.66, places=1)
        self.assertEqual(tp["results"]["bmep_regime"], "forced_induction")

    def test_all_calculator_topic_refs_exist(self) -> None:
        valid_ids = {t.id for t in kb.load_topics(REPO_ROOT)}
        samples = {
            "knock_freq": {"bore_mm": 85.0},
            "injector": {"rated_cc_min": 440.0},
            "ethanol": {"e_pct": 85.0},
            "air_mass": {"cylinders": 4, "disp_l": 2.0, "map_kpa": 100.0},
            "turbo": {"map_kpa": 200.0},
            "diesel_eoi": {"rpm": 3000.0, "duration_us": 1000.0, "soi_btdc": 10.0},
            "maf_scale": {"d_old_mm": 70.0, "d_new_mm": 80.0},
            "torque_power": {"rpm": 6000.0, "torque_nm": 250.0, "disp_l": 2.5},
        }
        self.assertEqual(set(samples.keys()), set(calc.CALCULATORS.keys()))
        for name, params in samples.items():
            res = calc.run_calculator(name, params)
            for ref in res.get("topic_refs", []):
                self.assertIn(
                    ref, valid_ids, f"Calculator '{name}' references unknown topic '{ref}'"
                )

    def test_calc_validation_and_cli_json(self) -> None:
        import json
        import subprocess

        with self.assertRaises(ValueError):
            calc.run_calculator("knock_freq", {"bore_mm": -10.0})
        with self.assertRaises(KeyError):
            calc.run_calculator("nonexistent", {})

        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "tools" / "kb.py"),
                "calc",
                "ethanol",
                "--e-pct",
                "85",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["calculator"], "ethanol")
        self.assertAlmostEqual(data["results"]["afr_stoich"], 9.81, places=1)


class TelemetryTests(unittest.TestCase):
    def test_mcp_recording_opt_out_and_gap_analysis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture_kb(root)
            kb.write_compiled_artifacts(root)
            log_path = root / "logs" / "usage.jsonl"

            # Opt-out prevents any log writes
            with mock.patch.dict(
                os.environ,
                {"ENGINE_KB_TELEMETRY": "0", "ENGINE_KB_TELEMETRY_PATH": str(log_path)},
                clear=False,
            ):
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_search_topics",
                            "arguments": {"query": "wall wetting"},
                        },
                    },
                    root,
                )
            self.assertFalse(log_path.exists())

            # Enable telemetry with a fixed session id to exercise full loop
            env = {
                "ENGINE_KB_TELEMETRY": "1",
                "ENGINE_KB_TELEMETRY_PATH": str(log_path),
                "ENGINE_KB_SESSION_ID": "sess_alpha",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                # Direct search hit
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_search_topics",
                            "arguments": {"query": "wall wetting"},
                        },
                    },
                    root,
                )
                # Zero-hit search
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_search_topics",
                            "arguments": {"query": "zzz_nonexistent_manifold_xyz"},
                        },
                    },
                    root,
                )
                # L1 -> L2 escalation in the same session
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_get_topic",
                            "arguments": {"topic_id": "wall_wetting_film", "level": "l1"},
                        },
                    },
                    root,
                )
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_get_topic",
                            "arguments": {"topic_id": "wall_wetting_film", "level": "l2"},
                        },
                    },
                    root,
                )
                # Missing topic error
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_get_topic",
                            "arguments": {"topic_id": "missing_topic_id", "level": "l1"},
                        },
                    },
                    root,
                )
                # Calculator call
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_calculate",
                            "arguments": {"calculator": "knock_freq", "params": {"bore_mm": 85.0}},
                        },
                    },
                    root,
                )
                # Resource read
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 8,
                        "method": "resources/read",
                        "params": {"uri": "engine-calibration-kb://graph/report"},
                    },
                    root,
                )

            events = telemetry.load_events(root, log_path=log_path)
            self.assertEqual(len(events), 7)
            self.assertEqual(events[0]["gen_ai.operation.name"], "execute_tool")
            self.assertEqual(events[0]["kb.channel"], "mcp")
            self.assertEqual(events[0]["kb.top_id"], "wall_wetting_film")
            self.assertEqual(events[1]["kb.hit_count"], 0)
            self.assertEqual(events[4]["status"], "error")
            self.assertEqual(events[4]["error.type"], "KeyError")
            self.assertEqual(events[6]["gen_ai.operation.name"], "read_resource")

            report = telemetry.analyze_usage(
                events,
                all_topic_ids={t.id for t in kb.load_topics(root)},
            )
            self.assertEqual(report["overview"]["total_events"], 7)
            self.assertEqual(report["overview"]["unique_sessions"], 1)
            self.assertEqual(report["overview"]["errors"], 1)
            self.assertEqual(report["coverage"]["read_topics"], 1)
            self.assertEqual(
                report["gaps"]["zero_hit_queries"][0]["query"], "zzz_nonexistent_manifold_xyz"
            )
            self.assertEqual(
                report["gaps"]["high_escalation_topics"][0]["topic_id"], "wall_wetting_film"
            )
            self.assertEqual(report["gaps"]["high_escalation_topics"][0]["l1_to_l2_escalations"], 1)
            self.assertTrue(report["gaps"]["suggestions"])

            md = telemetry.format_stats_report(report)
            self.assertIn("Zero-Hit Queries", md)
            self.assertIn("L1 -> L2 Escalations", md)
            self.assertIn("Suggested KB Improvements", md)

    def test_otlp_http_export_and_traceparent(self) -> None:
        import http.server
        import json
        import threading

        received: list[tuple[str, dict[str, str], dict[str, Any]]] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                received.append((self.path, hdrs, json.loads(raw.decode("utf-8"))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _write_fixture_kb(root)
                kb.write_compiled_artifacts(root)
                log_path = root / "logs" / "usage.jsonl"

                trace_id = "0123456789abcdef0123456789abcdef"
                parent_id = "fedcba9876543210"
                env = {
                    "ENGINE_KB_TELEMETRY": "1",
                    "ENGINE_KB_TELEMETRY_PATH": str(log_path),
                    "ENGINE_KB_OTLP_SYNC": "1",
                    "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}",
                    "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer%20secret123",
                    "OTEL_RESOURCE_ATTRIBUTES": "project.name=vq,deployment.environment=dev",
                    "OTEL_SERVICE_NAME": "ecal-test-svc",
                    "TRACEPARENT": f"00-{trace_id}-{parent_id}-01",
                }
                with mock.patch.dict(os.environ, env, clear=False):
                    resp = mcp_server.handle_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 99,
                            "method": "tools/call",
                            "params": {
                                "name": "engine_calibration_kb_calculate",
                                "arguments": {"calculator": "ethanol", "params": {"e_pct": 85.0}},
                            },
                        },
                        root,
                    )
                    assert resp is not None
                    self.assertFalse(resp["result"]["isError"])
        finally:
            server.shutdown()
            server.server_close()

        self.assertGreaterEqual(len(received), 2)
        by_path = {p: (h, pl) for p, h, pl in received}
        self.assertIn("/v1/traces", by_path)
        self.assertIn("/v1/metrics", by_path)
        hdrs, payload = by_path["/v1/traces"]
        self.assertEqual(hdrs.get("authorization"), "Bearer secret123")
        rs = payload["resourceSpans"][0]
        res_attrs = {a["key"]: a["value"]["stringValue"] for a in rs["resource"]["attributes"]}
        self.assertEqual(res_attrs["service.name"], "ecal-test-svc")
        self.assertEqual(res_attrs["project.name"], "vq")
        span = rs["scopeSpans"][0]["spans"][0]
        self.assertEqual(span["traceId"], trace_id)
        self.assertEqual(span["parentSpanId"], parent_id)
        self.assertEqual(span["name"], "execute_tool engine_calibration_kb_calculate")
        self.assertEqual(span["kind"], 2)
        self.assertEqual(span["status"]["code"], 1)
        span_attrs = {a["key"]: a["value"] for a in span["attributes"]}
        self.assertEqual(
            span_attrs["gen_ai.tool.name"]["stringValue"], "engine_calibration_kb_calculate"
        )
        self.assertEqual(span_attrs["kb.calculator"]["stringValue"], "ethanol")

        # Verify cumulative OTLP/HTTP metrics payload
        _, m_payload = by_path["/v1/metrics"]
        m_items = m_payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        m_by_name = {m["name"]: m for m in m_items}
        self.assertIn("kb_tool_calls", m_by_name)
        self.assertEqual(m_by_name["kb_tool_calls"]["sum"]["aggregationTemporality"], 2)
        self.assertIn("kb_tool_duration", m_by_name)

    def test_session_behavioral_signals_and_feedback_loop(self) -> None:
        import json
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture_kb(root)
            kb.write_compiled_artifacts(root)
            log_path = root / "logs" / "usage.jsonl"
            fb_path = root / "logs" / "feedback.jsonl"

            env = {
                "ENGINE_KB_TELEMETRY": "1",
                "ENGINE_KB_TELEMETRY_PATH": str(log_path),
                "ENGINE_KB_FEEDBACK_PATH": str(fb_path),
                "ENGINE_KB_SESSION_ID": "sess_behavior",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "",
                "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "",
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                # 1. Reformulation streak: two consecutive searches without get_topic;
                #    first returns an unopened top_id (abandoned), second triggers manual fallback.
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_search_topics",
                            "arguments": {"query": "speed density"},
                        },
                    },
                    root,
                )
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_search_topics",
                            "arguments": {"query": "wall wetting"},
                        },
                    },
                    root,
                )
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_search_manuals",
                            "arguments": {"query": "x-tau film decay constant"},
                        },
                    },
                    root,
                )
                # 2. Explicit feedback via MCP tool (one missing, one helpful)
                fb1_resp = mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_log_feedback",
                            "arguments": {
                                "verdict": "missing",
                                "topic_id": "wall_wetting_film",
                                "query": "x-tau film decay constant",
                                "note": "Add typical tau range vs coolant temperature",
                            },
                        },
                    },
                    root,
                )
                assert fb1_resp is not None and not fb1_resp["result"]["isError"]
                fb1 = json.loads(fb1_resp["result"]["content"][0]["text"])

                fb2_resp = mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "engine_calibration_kb_log_feedback",
                            "arguments": {
                                "verdict": "helpful",
                                "topic_id": "ve_airflow_model",
                                "note": "Charge temperature blend equation matched ECU behavior",
                            },
                        },
                    },
                    root,
                )
                assert fb2_resp is not None and not fb2_resp["result"]["isError"]

            events = telemetry.load_events(root, log_path=log_path)
            fb_items = telemetry.load_feedback(root, feedback_path=fb_path)
            report = telemetry.analyze_usage(events, feedback=fb_items)

            self.assertEqual(len(report["gaps"]["manual_fallbacks"]), 1)
            self.assertEqual(
                report["gaps"]["manual_fallbacks"][0]["manual_query"], "x-tau film decay constant"
            )
            self.assertEqual(len(report["gaps"]["query_reformulations"]), 1)
            self.assertEqual(report["gaps"]["query_reformulations"][0]["attempts"], 2)
            self.assertEqual(report["effectiveness"]["top1_abandon_rate_pct"], 100.0)
            self.assertEqual(report["effectiveness"]["feedback_helpful_rate_pct"], 50.0)
            self.assertEqual(report["feedback"]["open"], 1)
            self.assertEqual(report["gaps"]["open_feedback"][0]["id"], fb1["id"])

            md = telemetry.format_stats_report(report)
            self.assertIn("Effectiveness Signals", md)
            self.assertIn("Open Explicit Feedback", md)
            self.assertIn("KB -> Manual Fallbacks", md)
            self.assertIn("Query Reformulation Chains", md)

            # 3. Resolve feedback via CLI and verify it drops out of open_feedback
            cli_env = dict(os.environ)
            cli_env["ENGINE_KB_TELEMETRY_PATH"] = str(log_path)
            cli_env["ENGINE_KB_FEEDBACK_PATH"] = str(fb_path)
            cli_env["ENGINE_KB_TELEMETRY"] = "0"
            res_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "kb.py"),
                    "feedback",
                    "resolve",
                    fb1["id"],
                    "--note",
                    "Added tau vs ECT table",
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=cli_env,
                timeout=10,
                check=True,
            )
            resolved = json.loads(res_proc.stdout)
            self.assertEqual(resolved["status"], "resolved")
            remaining_open = telemetry.load_feedback(root, status="open", feedback_path=fb_path)
            self.assertEqual(remaining_open, [])

    def test_cli_telemetry_and_stats_command(self) -> None:
        import json
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "usage.jsonl"
            env = dict(os.environ)
            env["ENGINE_KB_TELEMETRY"] = "1"
            env["ENGINE_KB_TELEMETRY_PATH"] = str(log_path)
            env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
            env.pop("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", None)

            subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "kb.py"),
                    "search",
                    "wall wetting",
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=True,
            )
            stats_proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "tools" / "kb.py"), "stats", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=True,
            )
            stats = json.loads(stats_proc.stdout)
            self.assertEqual(stats["overview"]["total_events"], 1)
            self.assertEqual(stats["overview"]["channels"].get("cli"), 1)
            self.assertEqual(stats["by_tool"][0]["tool"], "engine_calibration_kb_search_topics")


if __name__ == "__main__":
    unittest.main()
