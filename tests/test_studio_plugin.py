"""Packaging, contract, read-only runtime, and release tests for the nulz.kb studio plugin."""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path
from typing import Any, Protocol

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_plugin_zip
import release_notes
import release_version

try:
    import nulz_studio_sdk
except ImportError:
    nulz_studio_sdk = None  # type: ignore[assignment]

REQUIRE_STUDIO_SDK = os.environ.get("NULZ_REQUIRE_STUDIO_SDK", "").strip().lower() in {
    "1",
    "true",
    "yes",
}

EXPECTED_READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "engine_calibration_kb_bootstrap",
        "engine_calibration_kb_search_topics",
        "engine_calibration_kb_get_topic",
        "engine_calibration_kb_diagnose_symptom",
        "engine_calibration_kb_trace_impact",
        "engine_calibration_kb_find_causal_path",
        "engine_calibration_kb_list_domains",
        "engine_calibration_kb_calculate",
    }
)


def _set_tree_readonly(root: Path) -> None:
    for dirpath, _dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        for fname in filenames:
            (base / fname).chmod(0o444)
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        Path(dirpath).chmod(0o555)


def _set_tree_writable(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        with contextlib.suppress(OSError):
            base.chmod(0o755)
        for fname in filenames:
            with contextlib.suppress(OSError):
                (base / fname).chmod(0o644)


def _snapshot_tree_paths(root: Path) -> set[str]:
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            found.add((base / name).relative_to(root).as_posix())
    return found


class _McpHandlerProtocol(Protocol):
    def handle_payload(self, payload: object, *, read_only: bool = False) -> object: ...


def _rpc(
    handler: _McpHandlerProtocol,
    method: str,
    params: dict[str, Any] | None = None,
    req_id: int = 1,
) -> dict[str, Any]:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    resp = handler.handle_payload(msg, read_only=True)
    assert isinstance(resp, dict), f"expected dict JSON-RPC response, got {resp!r}"
    return resp


class PluginPackagingTests(unittest.TestCase):
    def test_build_plugin_archive_contents_determinism_and_checksums(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s1 = build_plugin_zip.build_plugin_archive(
                output_dir=root / "out1", repo_root=REPO_ROOT
            )
            s2 = build_plugin_zip.build_plugin_archive(
                output_dir=root / "out2", repo_root=REPO_ROOT
            )

            self.assertEqual(s1.version, "0.0.0")
            self.assertEqual(s1.zip_path.name, "nulz-plugin-kb-v0.0.0.zip")
            self.assertEqual(s1.sha256, s2.sha256)
            self.assertEqual(s1.zip_path.read_bytes(), s2.zip_path.read_bytes())
            self.assertLessEqual(s1.file_count, build_plugin_zip.MAX_ZIP_MEMBERS)
            self.assertLessEqual(s1.uncompressed_bytes, build_plugin_zip.MAX_ZIP_UNCOMPRESSED_BYTES)

            expected_line = f"{s1.sha256}  {s1.zip_path.name}\n"
            self.assertEqual(s1.checksums_path.read_text(encoding="ascii"), expected_line)

            with zipfile.ZipFile(s1.zip_path, "r") as zf:
                names = set(zf.namelist())
                for req in (
                    "plugin.toml",
                    "plugin.py",
                    "kb_store.py",
                    "mcp_ext.py",
                    "README.md",
                    "kb_core/__init__.py",
                    "kb_core/_kb_model.py",
                    "kb_core/_kb_graph.py",
                    "kb_core/_kb_query.py",
                    "kb_core/_calc_fuel.py",
                    "kb_core/calc.py",
                    "data/pack.toml",
                    "data/domains.toml",
                    "data/sources.toml",
                    "data/bootstrap/00-core-invariants.md",
                    "data/bootstrap/profiles/si.md",
                    "data/build/GRAPH_REPORT.md",
                    "data/build/graph.json",
                    "data/build/tree.json",
                    "data/build/index.sqlite",
                ):
                    self.assertIn(req, names)

                topic_members = [
                    n for n in names if n.startswith("data/topics/") and n.endswith(".md")
                ]
                self.assertGreaterEqual(len(topic_members), 70)

                for forbidden_prefix in ("raw/", "logs/", ".git/", "tools/", "__pycache__/"):
                    self.assertFalse(
                        any(n.startswith(forbidden_prefix) for n in names),
                        f"unexpected {forbidden_prefix} member in plugin archive",
                    )

                pack_doc = tomllib.loads(zf.read("data/pack.toml").decode("utf-8"))
                self.assertEqual(pack_doc["pack"]["id"], "nulz.kb")
                self.assertEqual(pack_doc["pack"]["version"], "0.0.0")
                self.assertIn("index_sqlite", pack_doc["pack"]["assets"])

                # Bundled index.sqlite must be a valid FTS5 database.
                db_file = root / "check.sqlite"
                db_file.write_bytes(zf.read("data/build/index.sqlite"))
                conn = sqlite3.connect(f"{db_file.as_uri()}?mode=ro&immutable=1", uri=True)
                try:
                    count = conn.execute("SELECT count(*) FROM topics_fts").fetchone()[0]
                finally:
                    conn.close()
                self.assertEqual(count, len(topic_members))

    def test_version_stamping_and_invalid_semver_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for raw_ver, expected in (("1.2.3", "1.2.3"), ("v1.2.3-rc.1", "1.2.3-rc.1")):
                summary = build_plugin_zip.build_plugin_archive(
                    output_dir=root / expected,
                    repo_root=REPO_ROOT,
                    version=raw_ver,
                )
                self.assertEqual(summary.version, expected)
                self.assertEqual(summary.zip_path.name, f"nulz-plugin-kb-v{expected}.zip")
                with zipfile.ZipFile(summary.zip_path, "r") as zf:
                    plugin_ver = tomllib.loads(zf.read("plugin.toml").decode("utf-8"))["plugin"][
                        "version"
                    ]
                    pack_ver = tomllib.loads(zf.read("data/pack.toml").decode("utf-8"))["pack"][
                        "version"
                    ]
                self.assertEqual(plugin_ver, expected)
                self.assertEqual(pack_ver, expected)

            for bad in ("", "  ", "1.2", "not-semver", "1.2.3+build.1", "1.2.3-rc.01", "vv1.2.3"):
                with self.assertRaises(ValueError):
                    build_plugin_zip.build_plugin_archive(
                        output_dir=root / "bad",
                        repo_root=REPO_ROOT,
                        version=bad,
                    )

            multi = (
                '[other]\nversion = "9.9.9"\n\n[plugin]\nid = "nulz.kb"\nversion = "0.0.0" # dev\n'
            )
            stamped = build_plugin_zip._stamp_plugin_toml_version(multi, "1.0.0")
            parsed = tomllib.loads(stamped)
            self.assertEqual(parsed["other"]["version"], "9.9.9")
            self.assertEqual(parsed["plugin"]["version"], "1.0.0")
            self.assertIn("# dev", stamped)

            with self.assertRaises(ValueError):
                build_plugin_zip._stamp_plugin_toml_version('[other]\nversion = "0.0.0"\n', "1.0.0")

    def test_ast_self_contained_import_guard(self) -> None:
        for bad_src in (
            "import tools\n",
            "from tools.kb_core import _kb_model\n",
            "import kb\n",
            "import calc\n",
            "import nulz\n",
            "from nulz.plugins import api\n",
            "import PySide6\n",
            "from ..escape import x\n",
        ):
            with self.assertRaises(ValueError):
                build_plugin_zip._require_self_contained_source("sample.py", bad_src, depth=0)

        with self.assertRaises(ValueError):
            build_plugin_zip._require_self_contained_source(
                "kb_core/mod.py",
                "from nulz_studio_sdk import PluginManifest\n",
                depth=1,
                allow_sdk=False,
            )

        ok_src = (
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from tools.kb_core import _kb_model\n"
            "from nulz_studio_sdk import PluginManifest\n"
            "from .kb_store import ReadOnlyKbStore\n"
        )
        self.assertEqual(
            build_plugin_zip._require_self_contained_source("plugin.py", ok_src, depth=0),
            ok_src.encode("utf-8"),
        )

    def test_stale_build_artifact_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_repo = Path(td) / "repo"
            for item in ("plugin", "bootstrap", "topics", "build"):
                shutil.copytree(REPO_ROOT / item, fake_repo / item)
            shutil.copytree(REPO_ROOT / "tools" / "kb_core", fake_repo / "tools" / "kb_core")
            shutil.copy2(REPO_ROOT / "domains.toml", fake_repo / "domains.toml")
            shutil.copy2(REPO_ROOT / "sources.toml", fake_repo / "sources.toml")
            (fake_repo / "build" / "graph.json").write_text('{"stale": true}\n', encoding="utf-8")

            with self.assertRaises(ValueError) as ctx:
                build_plugin_zip.build_plugin_archive(
                    output_dir=Path(td) / "out",
                    repo_root=fake_repo,
                )
            self.assertIn("stale compiled artifact", str(ctx.exception))


class ReleaseHelpersTests(unittest.TestCase):
    def test_release_version_resolution_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            git_bin = shutil.which("git")
            if git_bin is None:
                self.skipTest("git is not installed")
            subprocess.run([git_bin, "init", "-q"], cwd=repo, check=True)
            subprocess.run(
                [git_bin, "config", "user.email", "ci@example.com"], cwd=repo, check=True
            )
            subprocess.run([git_bin, "config", "user.name", "CI"], cwd=repo, check=True)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run([git_bin, "add", "README.md"], cwd=repo, check=True)
            subprocess.run(
                [git_bin, "commit", "-q", "-m", "feat(kb): initial"], cwd=repo, check=True
            )
            head = subprocess.check_output(
                [git_bin, "rev-parse", "HEAD"], cwd=repo, text=True
            ).strip()

            m_rc = release_version.resolve_release_metadata(
                bump="rc", head_sha=head, repo_root=repo
            )
            self.assertEqual(
                (m_rc.version, m_rc.tag, m_rc.prerelease), ("1.0.0-rc.1", "v1.0.0-rc.1", True)
            )

            m_minor = release_version.resolve_release_metadata(
                bump="minor", head_sha=head, repo_root=repo
            )
            self.assertEqual(
                (m_minor.version, m_minor.tag, m_minor.prerelease), ("1.0.0", "v1.0.0", False)
            )

            subprocess.run([git_bin, "tag", "v1.0.0-rc.1"], cwd=repo, check=True)
            m_rc2 = release_version.resolve_release_metadata(
                bump="rc", head_sha=head, repo_root=repo
            )
            self.assertEqual(m_rc2.version, "1.0.0-rc.2")
            m_patch = release_version.resolve_release_metadata(
                bump="patch", head_sha=head, repo_root=repo
            )
            self.assertEqual(m_patch.version, "1.0.0")

            for bad in ("0.0.0", "v0.0.0", "1.0.0+meta", "bad"):
                with self.assertRaises(ValueError):
                    release_version.resolve_release_metadata(input_tag=bad, repo_root=repo)

    def test_release_notes_and_checksums_ascii(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            summary = build_plugin_zip.build_plugin_archive(
                output_dir=root / "assets",
                repo_root=REPO_ROOT,
                version="1.0.0",
            )
            notes_path = root / "release-notes.md"
            sums_path = release_notes.write_release_notes(
                root / "assets",
                notes_path,
                version="1.0.0",
                revision="HEAD",
                root=REPO_ROOT,
            )
            notes = notes_path.read_text(encoding="utf-8")
            self.assertTrue(notes.isascii(), "release notes must be pure ASCII")
            self.assertIn("# nulz kb v1.0.0", notes)
            self.assertIn("nulz-plugin-kb-v1.0.0.zip", notes)
            self.assertIn(summary.sha256, notes)

            expected_digest = hashlib.sha256(summary.zip_path.read_bytes()).hexdigest()
            self.assertEqual(
                sums_path.read_text(encoding="ascii"),
                f"{expected_digest}  nulz-plugin-kb-v1.0.0.zip\n",
            )


class StudioPluginSdkTests(unittest.TestCase):
    def setUp(self) -> None:
        if nulz_studio_sdk is None:
            if REQUIRE_STUDIO_SDK:
                self.fail(
                    "nulz_studio_sdk is required (NULZ_REQUIRE_STUDIO_SDK=1) but not installed"
                )
            self.skipTest("nulz_studio_sdk dev dependency is not installed in this environment")

    def _assert_all_mcp_tools(self, handler: _McpHandlerProtocol, *, expected_version: str) -> None:
        init = _rpc(handler, "initialize", {"protocolVersion": "2025-06-18"}, req_id=1)
        self.assertEqual(init["result"]["serverInfo"]["name"], "engine-calibration-kb")
        self.assertEqual(init["result"]["serverInfo"]["version"], expected_version)
        self.assertIn("engine_calibration_kb_bootstrap", init["result"]["instructions"])
        self.assertNotIn("log_feedback", init["result"]["instructions"])
        self.assertNotIn("search_manuals", init["result"]["instructions"])

        ping = _rpc(handler, "ping", req_id=2)
        self.assertEqual(ping["result"], {})

        tools_resp = _rpc(handler, "tools/list", req_id=3)
        tools = tools_resp["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(names, EXPECTED_READONLY_TOOLS)
        for spec in tools:
            self.assertTrue(spec["annotations"]["readOnlyHint"], spec["name"])
            self.assertFalse(spec["annotations"]["destructiveHint"], spec["name"])

        boot = _rpc(
            handler,
            "tools/call",
            {"name": "engine_calibration_kb_bootstrap", "arguments": {"profile": "si"}},
            req_id=4,
        )
        self.assertFalse(boot["result"]["isError"])
        boot_text = boot["result"]["content"][0]["text"]
        self.assertIn("Core Calibration Invariants", boot_text)
        self.assertIn("Routing Map & MCP Quick Tools", boot_text)
        self.assertIn("engine_calibration_kb_search_topics", boot_text)
        self.assertNotIn("tools/kb.py", boot_text)
        self.assertLessEqual(len(boot_text.encode("utf-8")), 24 * 1024)

        search = _rpc(
            handler,
            "tools/call",
            {
                "name": "engine_calibration_kb_search_topics",
                "arguments": {"query": "Bosch MG1 Aurix GPF", "limit": 3},
            },
            req_id=5,
        )
        self.assertFalse(search["result"]["isError"])
        search_data = search["result"]["structuredContent"]
        self.assertIn("platform_bosch_mg1_md1_modern", [d["id"] for d in search_data["direct"]])

        topic_l1 = _rpc(
            handler,
            "tools/call",
            {
                "name": "engine_calibration_kb_get_topic",
                "arguments": {"topic_id": "knock_detonation_lspi_physics", "level": "l1"},
            },
            req_id=6,
        )
        self.assertFalse(topic_l1["result"]["isError"])
        self.assertIn("knock_detonation_lspi_physics", topic_l1["result"]["content"][0]["text"])

        topic_l0 = _rpc(
            handler,
            "tools/call",
            {
                "name": "engine_calibration_kb_get_topic",
                "arguments": {"topic_id": "knock_detonation_lspi_physics", "level": "l0"},
            },
            req_id=7,
        )
        self.assertFalse(topic_l0["result"]["isError"])
        self.assertIn("knock_detonation_lspi_physics", topic_l0["result"]["content"][0]["text"])

        bad_topic = _rpc(
            handler,
            "tools/call",
            {
                "name": "engine_calibration_kb_get_topic",
                "arguments": {"topic_id": "nonexistent_topic_id", "level": "l1"},
            },
            req_id=8,
        )
        self.assertTrue(bad_topic["result"]["isError"])

        diag = _rpc(
            handler,
            "tools/call",
            {
                "name": "engine_calibration_kb_diagnose_symptom",
                "arguments": {"symptom": "GDI HPFP rail pressure drop P0087"},
            },
            req_id=9,
        )
        self.assertFalse(diag["result"]["isError"])
        self.assertEqual(
            diag["result"]["structuredContent"]["matches"][0]["symptom_id"],
            "symptom_gdi_hpfp_rail_pressure_drop",
        )

        impact = _rpc(
            handler,
            "tools/call",
            {
                "name": "engine_calibration_kb_trace_impact",
                "arguments": {"topic_id": "speed_density_ve_model", "depth": 2},
            },
            req_id=10,
        )
        self.assertFalse(impact["result"]["isError"])
        self.assertTrue(impact["result"]["structuredContent"]["impacted"])

        path = _rpc(
            handler,
            "tools/call",
            {
                "name": "engine_calibration_kb_find_causal_path",
                "arguments": {
                    "from_id": "vvt_cam_phasing_overlap_iegr",
                    "to_id": "speed_density_ve_model",
                },
            },
            req_id=11,
        )
        self.assertFalse(path["result"]["isError"])
        self.assertNotEqual(path["result"]["structuredContent"]["mode"], "unreachable")

        domains = _rpc(
            handler,
            "tools/call",
            {"name": "engine_calibration_kb_list_domains", "arguments": {"profile": "diesel"}},
            req_id=12,
        )
        self.assertFalse(domains["result"]["isError"])
        self.assertIn("10-diesel-ci", domains["result"]["content"][0]["text"])

        calc_list = _rpc(
            handler,
            "tools/call",
            {"name": "engine_calibration_kb_calculate", "arguments": {"calculator": "list"}},
            req_id=13,
        )
        self.assertFalse(calc_list["result"]["isError"])
        self.assertIn("knock_freq", calc_list["result"]["structuredContent"])

        calc_kf = _rpc(
            handler,
            "tools/call",
            {
                "name": "engine_calibration_kb_calculate",
                "arguments": {"calculator": "knock_freq", "params": {"bore_mm": 85.0}},
            },
            req_id=14,
        )
        self.assertFalse(calc_kf["result"]["isError"])
        self.assertAlmostEqual(
            calc_kf["result"]["structuredContent"]["results"]["mode_1_circumferential_khz"],
            6.74,
            places=1,
        )

        calc_bad = _rpc(
            handler,
            "tools/call",
            {
                "name": "engine_calibration_kb_calculate",
                "arguments": {"calculator": "knock_freq", "params": {"bore_mm": -5.0}},
            },
            req_id=15,
        )
        self.assertTrue(calc_bad["result"]["isError"])

    def test_verify_plugin_contract_zip_and_extracted_dir(self) -> None:
        assert nulz_studio_sdk is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for raw_ver, expected in (
                (None, "0.0.0"),
                ("1.0.0", "1.0.0"),
                ("v1.0.0-rc.1", "1.0.0-rc.1"),
            ):
                summary = build_plugin_zip.build_plugin_archive(
                    output_dir=root / f"dist-{expected}",
                    repo_root=REPO_ROOT,
                    version=raw_ver,
                )
                for host_api in ("1.0", nulz_studio_sdk.PLUGIN_API_VERSION):
                    report = nulz_studio_sdk.verify_plugin_contract(
                        summary.zip_path,
                        api_version=host_api,
                    )
                    self.assertTrue(
                        report.passed, f"verify_plugin_contract failed: {report.issues}"
                    )
                    self.assertEqual(report.plugin_id, "nulz.kb")
                    self.assertEqual(report.errors, ())
                    self.assertEqual(report.warnings, ())
                    assert report.manifest is not None
                    self.assertEqual(report.manifest.version, expected)
                    self.assertEqual(report.manifest.api_version, "1.0")
                    self.assertEqual(
                        report.owned_capabilities,
                        {"mcp_extension": ("nulz.kb.mcp",)},
                    )

                extract_dir = root / f"ext-{expected}"
                with zipfile.ZipFile(summary.zip_path, "r") as zf:
                    zf.extractall(extract_dir)
                dir_report = nulz_studio_sdk.verify_plugin_contract(extract_dir, api_version="1.0")
                self.assertTrue(dir_report.passed, f"dir verify failed: {dir_report.issues}")
                self.assertEqual(dir_report.errors, ())
                self.assertEqual(dir_report.warnings, ())

            self.assertFalse(any(k == "PySide6" or k.startswith("PySide6.") for k in sys.modules))

    def test_plugin_host_readonly_directory_inprocess_mcp_and_isolation(self) -> None:
        assert nulz_studio_sdk is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            summary = build_plugin_zip.build_plugin_archive(
                output_dir=root / "dist",
                repo_root=REPO_ROOT,
                version="1.0.0",
            )
            plugins_dir = root / "plugins"
            plugin_dir = plugins_dir / "nulz.kb"
            with zipfile.ZipFile(summary.zip_path, "r") as zf:
                zf.extractall(plugin_dir)

            before_files = _snapshot_tree_paths(plugin_dir)
            _set_tree_readonly(plugin_dir)
            try:
                pre_modules = set(sys.modules.keys())
                pre_sys_path = list(sys.path)

                host = nulz_studio_sdk.PluginHost(api_version="1.0")
                records = host.load_core(
                    include_entry_points=False,
                    plugin_dirs=(plugins_dir,),
                )
                self.assertEqual(len(records), 1)
                rec = records[0]
                self.assertEqual(rec.plugin_id, "nulz.kb")
                self.assertEqual(rec.state, "loaded", rec.error)
                assert rec.manifest is not None
                self.assertEqual(rec.manifest.version, "1.0.0")
                self.assertEqual(rec.owned_capabilities, {"mcp_extension": ("nulz.kb.mcp",)})

                fragments = host.mcp_extensions.system_prompt_fragments()
                self.assertEqual(len(fragments), 1)
                self.assertIn("engine-calibration-kb", fragments[0])

                servers = host.mcp_extensions.build_readonly_servers(None)
                self.assertEqual(list(servers.keys()), ["engine-calibration-kb"])
                handler = servers["engine-calibration-kb"]
                self._assert_all_mcp_tools(handler, expected_version="1.0.0")

                # Verify thread safety under concurrent read-only search/topic/calc calls.
                def _worker(idx: int) -> bool:
                    r1 = _rpc(
                        handler,
                        "tools/call",
                        {
                            "name": "engine_calibration_kb_search_topics",
                            "arguments": {"query": "knock detonation", "limit": 3},
                        },
                        req_id=100 + idx,
                    )
                    r2 = _rpc(
                        handler,
                        "tools/call",
                        {
                            "name": "engine_calibration_kb_calculate",
                            "arguments": {"calculator": "ethanol", "params": {"e_pct": 85.0}},
                        },
                        req_id=200 + idx,
                    )
                    return not r1["result"]["isError"] and not r2["result"]["isError"]

                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    outcomes = list(pool.map(_worker, range(8)))
                self.assertTrue(all(outcomes))

                # Plugin must not mutate sys.path or write files into the read-only directory.
                self.assertEqual(list(sys.path), pre_sys_path)
                self.assertEqual(_snapshot_tree_paths(plugin_dir), before_files)

                # Every newly loaded plugin module must stay scoped under _nulz_plugin_*.
                added_while_loaded = set(sys.modules.keys()) - pre_modules
                plugin_scoped = {k for k in added_while_loaded if k.startswith("_nulz_plugin_")}
                self.assertTrue(plugin_scoped)
                leaked_top = {
                    k
                    for k in added_while_loaded
                    if k.split(".", 1)[0]
                    in {
                        "kb",
                        "calc",
                        "kb_core",
                        "kb_store",
                        "mcp_ext",
                        "plugin",
                        "tools",
                        "_kb_model",
                        "_kb_graph",
                        "_kb_query",
                        "_calc_fuel",
                    }
                }
                self.assertEqual(leaked_top, set())

                # Unload must unregister providers and purge all plugin-scoped sys.modules entries.
                self.assertTrue(host.unload_plugin("nulz.kb"))
                self.assertEqual(host.mcp_extensions.providers(), ())
                remaining = {k for k in plugin_scoped if k in sys.modules}
                self.assertEqual(remaining, set())

                # In-flight tool calls on an already-acquired handler must still succeed cleanly
                # after unload_plugin() without re-importing modules into sys.modules.
                inflight = _rpc(
                    handler,
                    "tools/call",
                    {
                        "name": "engine_calibration_kb_search_topics",
                        "arguments": {"query": "knock detonation", "limit": 2},
                    },
                    req_id=300,
                )
                self.assertFalse(inflight["result"]["isError"], inflight)
                self.assertTrue(inflight["result"]["structuredContent"]["direct"])
                self.assertEqual({k for k in plugin_scoped if k in sys.modules}, set())
            finally:
                _set_tree_writable(plugin_dir)

    def test_plugin_host_direct_zip_load_and_readonly_fallback(self) -> None:
        assert nulz_studio_sdk is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            summary = build_plugin_zip.build_plugin_archive(
                output_dir=root / "dist",
                repo_root=REPO_ROOT,
                version="1.1.0",
            )

            # 1. Direct .zip load inside a read-only plugins directory (zero extraction/writes),
            # including decoy host domains.toml + malformed topics/ next to the .zip archive.
            zip_plugins_dir = root / "zip_plugins"
            (zip_plugins_dir / "topics" / "decoy").mkdir(parents=True)
            (zip_plugins_dir / "domains.toml").write_text("domains = []\n", encoding="utf-8")
            (zip_plugins_dir / "topics" / "decoy" / "bad.md").write_text(
                "not valid frontmatter\n", encoding="utf-8"
            )
            zip_target = zip_plugins_dir / "nulz.kb.zip"
            shutil.copy2(summary.zip_path, zip_target)
            before_zip_dir = _snapshot_tree_paths(zip_plugins_dir)
            _set_tree_readonly(zip_plugins_dir)
            try:
                host = nulz_studio_sdk.PluginHost(api_version="1.0")
                records = host.load_core(
                    include_entry_points=False,
                    plugin_dirs=(zip_plugins_dir,),
                )
                kb_recs = [r for r in records if r.plugin_id == "nulz.kb"]
                self.assertEqual(len(kb_recs), 1)
                self.assertEqual(kb_recs[0].state, "loaded", kb_recs[0].error)
                servers = host.mcp_extensions.build_readonly_servers(None)
                self._assert_all_mcp_tools(
                    servers["engine-calibration-kb"], expected_version="1.1.0"
                )
                self.assertTrue(host.unload_plugin("nulz.kb"))
                self.assertEqual(_snapshot_tree_paths(zip_plugins_dir), before_zip_dir)
            finally:
                _set_tree_writable(zip_plugins_dir)

            # 2. Read-only directory missing build/index.sqlite still searches via :memory: FTS5.
            no_idx_plugins = root / "no_idx_plugins"
            no_idx_dir = no_idx_plugins / "nulz.kb"
            with zipfile.ZipFile(summary.zip_path, "r") as zf:
                zf.extractall(no_idx_dir)
            (no_idx_dir / "data" / "build" / "index.sqlite").unlink()
            _set_tree_readonly(no_idx_dir)
            try:
                host2 = nulz_studio_sdk.PluginHost(api_version="1.0")
                recs2 = host2.load_core(
                    include_entry_points=False,
                    plugin_dirs=(no_idx_plugins,),
                )
                self.assertEqual(recs2[0].state, "loaded", recs2[0].error)
                handler2 = host2.mcp_extensions.build_readonly_servers(None)[
                    "engine-calibration-kb"
                ]
                res = _rpc(
                    handler2,
                    "tools/call",
                    {
                        "name": "engine_calibration_kb_search_topics",
                        "arguments": {"query": "wall wetting tip-in", "limit": 3},
                    },
                )
                self.assertFalse(res["result"]["isError"])
                self.assertTrue(res["result"]["structuredContent"]["direct"])
                self.assertFalse((no_idx_dir / "data" / "build" / "index.sqlite").exists())
                self.assertTrue(host2.unload_plugin("nulz.kb"))
            finally:
                _set_tree_writable(no_idx_dir)

            # 3. Corrupt index.sqlite in ZIP (valid SQLite header without topics_fts table) must
            # fall back to rebuilt :memory: FTS5 (BM25 ranking, not degraded substring fallback).
            corrupt_zip_dir = root / "corrupt_zip_plugins"
            corrupt_zip_dir.mkdir()
            empty_db_path = root / "empty.sqlite"
            with contextlib.closing(sqlite3.connect(empty_db_path)) as conn:
                conn.execute("CREATE TABLE unrelated(x INTEGER)")
                conn.commit()
            empty_db_bytes = empty_db_path.read_bytes()
            corrupt_zip = corrupt_zip_dir / "nulz.kb.zip"
            with (
                zipfile.ZipFile(summary.zip_path, "r") as zin,
                zipfile.ZipFile(corrupt_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout,
            ):
                for info in zin.infolist():
                    data = (
                        empty_db_bytes
                        if info.filename == "data/build/index.sqlite"
                        else zin.read(info.filename)
                    )
                    zout.writestr(info, data)
            host3 = nulz_studio_sdk.PluginHost(api_version="1.0")
            recs3 = host3.load_core(include_entry_points=False, plugin_dirs=(corrupt_zip_dir,))
            self.assertEqual(recs3[0].state, "loaded", recs3[0].error)
            handler3 = host3.mcp_extensions.build_readonly_servers(None)["engine-calibration-kb"]
            res3 = _rpc(
                handler3,
                "tools/call",
                {
                    "name": "engine_calibration_kb_search_topics",
                    "arguments": {"query": "Bosch MG1 Aurix GPF", "limit": 3},
                },
            )
            self.assertFalse(res3["result"]["isError"], res3)
            direct3 = res3["result"]["structuredContent"]["direct"]
            self.assertEqual(direct3[0]["id"], "platform_bosch_mg1_md1_modern")
            plugin_obj = host3.get_plugin("nulz.kb")
            assert plugin_obj is not None
            self.assertFalse(plugin_obj.store._fts5_unavailable)
            self.assertTrue(host3.unload_plugin("nulz.kb"))

            # 4. Missing kb_core/ in a plugin archive fails verify_plugin_contract() fail-closed.
            broken_zip = root / "broken-no-core.zip"
            with (
                zipfile.ZipFile(summary.zip_path, "r") as zin,
                zipfile.ZipFile(broken_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout,
            ):
                for info in zin.infolist():
                    if info.filename.startswith("kb_core/"):
                        continue
                    zout.writestr(info, zin.read(info.filename))
            broken_rep = nulz_studio_sdk.verify_plugin_contract(broken_zip, api_version="1.0")
            self.assertFalse(broken_rep.passed)
            self.assertTrue(any(i.code == "load_failed" for i in broken_rep.errors))

    def test_isolated_subprocess_without_repo_checkout_or_module_collisions(self) -> None:
        assert nulz_studio_sdk is not None
        sdk_parent = str(Path(nulz_studio_sdk.__file__).resolve().parent.parent)
        import nulz_telemetry

        tel_parent = str(Path(nulz_telemetry.__file__).resolve().parent.parent)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            summary = build_plugin_zip.build_plugin_archive(
                output_dir=root / "dist",
                repo_root=REPO_ROOT,
                version="1.0.0",
            )
            plugins_dir = root / "plugins"
            plugin_dir = plugins_dir / "nulz.kb"
            with zipfile.ZipFile(summary.zip_path, "r") as zf:
                zf.extractall(plugin_dir)
            _set_tree_readonly(plugin_dir)
            try:
                script = (
                    "import json, sys\n"
                    "sys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
                    "from nulz_studio_sdk import PluginHost, verify_plugin_contract\n"
                    "rep = verify_plugin_contract(sys.argv[3], api_version='1.0')\n"
                    "assert rep.passed and not rep.errors and not rep.warnings, rep.issues\n"
                    "host = PluginHost(api_version='1.0')\n"
                    "recs = host.load_core(\n"
                    "    include_entry_points=False, plugin_dirs=(sys.argv[4],)\n"
                    ")\n"
                    "assert len(recs) == 1 and recs[0].state == 'loaded', recs\n"
                    "srvs = host.mcp_extensions.build_readonly_servers(None)\n"
                    "srv = srvs['engine-calibration-kb']\n"
                    "resp = srv.handle_payload({\n"
                    "    'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',\n"
                    "    'params': {'name': 'engine_calibration_kb_search_topics', "
                    "'arguments': {'query': 'knock', 'limit': 2}},\n"
                    "}, read_only=True)\n"
                    "assert not resp['result']['isError'], resp\n"
                    "assert resp['result']['structuredContent']['direct'], resp\n"
                    "forbidden = {\n"
                    "    'kb', 'calc', 'kb_core', 'kb_store', 'mcp_ext', 'plugin', 'tools',\n"
                    "    '_kb_model', '_kb_graph', '_kb_query', '_calc_fuel', 'PySide6',\n"
                    "}\n"
                    "leaked = forbidden.intersection(sys.modules)\n"
                    "assert not leaked, f'leaked modules: {sorted(leaked)}'\n"
                    "assert host.unload_plugin('nulz.kb')\n"
                    "plugin_mods = [m for m in sys.modules if m.startswith('_nulz_plugin_')]\n"
                    "assert not plugin_mods, f'remaining plugin modules: {plugin_mods}'\n"
                )
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        script,
                        sdk_parent,
                        tel_parent,
                        str(summary.zip_path),
                        str(plugins_dir),
                    ],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode, 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
                )
            finally:
                _set_tree_writable(plugin_dir)


if __name__ == "__main__":
    unittest.main()
