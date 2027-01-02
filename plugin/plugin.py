"""External Engine Calibration Knowledge Base plugin (``id = "nulz.kb"``) for ``nulz studio``."""

from __future__ import annotations

import tomllib
import zipfile
from pathlib import Path

if __package__ is None or not __package__:
    # When PluginHost loads a directory plugin with entrypoint "plugin:create_plugin",
    # __package__ is empty. Promoting this module into a package rooted at its own
    # directory makes relative imports work identically across directory, .zip, and
    # normal package imports while keeping all submodule names under <__name__>.* so
    # PluginHost.unload_plugin() purges them with zero sys.modules leaks.
    _pkg_dir = [str(Path(__file__).resolve().parent)]
    globals()["__path__"] = _pkg_dir
    __package__ = __name__
    if __spec__ is not None:
        __spec__.submodule_search_locations = _pkg_dir

from nulz_studio_sdk import PluginContext, PluginManifest

from .kb_store import ReadOnlyKbStore
from .mcp_ext import KbMcpExtensionProvider

KB_PLUGIN_ID = "nulz.kb"
KB_PLUGIN_NAME = "Engine Calibration Knowledge Base"
KB_PLUGIN_API_VERSION = "1.0"
KB_PLUGIN_CAPABILITIES: tuple[str, ...] = ("mcp_extension",)
KB_PLUGIN_DESCRIPTION = (
    "In-process ICE and ECU calibration knowledge base: layered topic lookup (L0/L1/L2), "
    "hybrid FTS5 + PageRank search, symptom root-cause diagnosis, causal impact and path "
    "tracing, and physics-grounded calibration calculators exposed via the read-only "
    "engine-calibration-kb MCP server."
)
KB_PLUGIN_TAGS: tuple[str, ...] = (
    "kb",
    "calibration",
    "mcp",
    "ice",
    "ecu",
    "diagnostics",
    "calculators",
)


def _read_sibling_manifest_bytes() -> bytes:
    toml_path = Path(__file__).resolve().with_name("plugin.toml")
    if toml_path.is_file():
        return toml_path.read_bytes()
    loader = globals().get("__loader__")
    archive = getattr(loader, "archive", None)
    if isinstance(archive, str) and archive:
        archive_path = Path(archive)
        if archive_path.is_file():
            prefix = str(getattr(loader, "prefix", "") or "").replace("\\", "/")
            candidates = (f"{prefix}plugin.toml", "plugin.toml") if prefix else ("plugin.toml",)
            with zipfile.ZipFile(archive_path, "r") as zf:
                names = set(zf.namelist())
                for member in candidates:
                    if member in names:
                        return zf.read(member)
    raise FileNotFoundError(f"sibling plugin.toml not found next to {__file__}")


def _load_plugin_version() -> str:
    doc = tomllib.loads(_read_sibling_manifest_bytes().decode("utf-8"))
    plugin_tbl = doc.get("plugin")
    if not isinstance(plugin_tbl, dict):
        raise TypeError("plugin.toml is missing [plugin] table")
    version = str(plugin_tbl.get("version") or "").strip()
    if not version:
        raise ValueError("plugin.toml is missing [plugin].version")
    return version


KB_PLUGIN_VERSION: str = _load_plugin_version()


class KbPlatformPlugin:
    """Self-contained Engine Calibration Knowledge Base plugin for ``nulz studio`` API v1.0."""

    manifest = PluginManifest(
        plugin_id=KB_PLUGIN_ID,
        name=KB_PLUGIN_NAME,
        version=KB_PLUGIN_VERSION,
        api_version=KB_PLUGIN_API_VERSION,
        description=KB_PLUGIN_DESCRIPTION,
        author="nulz-org",
        capabilities=KB_PLUGIN_CAPABILITIES,
        builtin=False,
        source="external",
        default_enabled=True,
        requires_restart_on_toggle=False,
        homepage="https://github.com/nulz-org/kb",
        tags=KB_PLUGIN_TAGS,
    )

    def __init__(self, *, data_root: Path | None = None) -> None:
        self.store = ReadOnlyKbStore(data_root=data_root)
        self.mcp_extension = KbMcpExtensionProvider(
            store=self.store,
            server_version=KB_PLUGIN_VERSION,
        )

    def register_core(self, ctx: PluginContext) -> None:
        """Register the toolkit-free ``engine-calibration-kb`` MCP extension."""
        ctx.register_mcp_extension(self.mcp_extension)


def create_plugin(*, data_root: Path | None = None) -> KbPlatformPlugin:
    """Entrypoint factory referenced by ``plugin.toml`` (``plugin:create_plugin``)."""
    return KbPlatformPlugin(data_root=data_root)


__all__ = [
    "KB_PLUGIN_API_VERSION",
    "KB_PLUGIN_CAPABILITIES",
    "KB_PLUGIN_DESCRIPTION",
    "KB_PLUGIN_ID",
    "KB_PLUGIN_NAME",
    "KB_PLUGIN_TAGS",
    "KB_PLUGIN_VERSION",
    "KbPlatformPlugin",
    "create_plugin",
]
