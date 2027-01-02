"""Read-only, self-contained KB data store for the ``nulz.kb`` studio plugin.

Loads bundled knowledge-base data strictly from the plugin's own ``data/``
directory, ``.zip`` archive, or an explicitly supplied ``data_root`` without
writing any files, mutating ``sys.path``, or retaining open SQLite/ZIP handles.
"""

from __future__ import annotations

import contextlib
import importlib
import sqlite3
import stat
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from types import ModuleType

_MAX_ZIP_MEMBER_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class _KbCoreModules:
    """Direct references to the plugin-scoped ``kb_core`` submodules."""

    model: ModuleType
    graph: ModuleType
    query: ModuleType
    calc: ModuleType


def _import_bundled_submodule(pkg: str, submodule: str) -> ModuleType:
    if not pkg:
        raise RuntimeError(
            f"Bundled kb_core.{submodule} requires a plugin package namespace; "
            "load nulz.kb via PluginHost or a built archive"
        )
    try:
        return importlib.import_module(f"{pkg}.kb_core.{submodule}")
    except ImportError as exc:
        raise RuntimeError(
            f"Bundled kb_core.{submodule} module is unavailable; rebuild the nulz.kb plugin archive"
        ) from exc


def _load_kb_core_modules() -> _KbCoreModules:
    """Import and cache all bundled ``kb_core`` modules once inside ``__package__``."""
    pkg = __package__ if (__package__ is not None and __package__) else ""
    return _KbCoreModules(
        model=_import_bundled_submodule(pkg, "_kb_model"),
        graph=_import_bundled_submodule(pkg, "_kb_graph"),
        query=_import_bundled_submodule(pkg, "_kb_query"),
        calc=_import_bundled_submodule(pkg, "calc"),
    )


def _is_ignored_zip_member(raw_name: str) -> bool:
    norm = raw_name.replace("\\", "/")
    parts = [seg for seg in norm.split("/") if seg]
    return bool(parts) and (parts[0] == "__MACOSX" or parts[-1].startswith("._"))


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def _is_zip_dir(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    return info.is_dir() or stat.S_ISDIR(mode)


def _canonical_zip_member(raw_name: str) -> str:
    cleaned = raw_name.replace("\\", "/").strip("/")
    parts = [seg for seg in cleaned.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in parts):
        raise ValueError(f"Unsafe path traversal in plugin archive member: {raw_name!r}")
    return "/".join(parts)


def _read_zip_member_bounded(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    if _is_zip_symlink(info) or _is_zip_dir(info):
        raise ValueError(f"Expected regular file in plugin archive: {info.filename!r}")
    if info.file_size > _MAX_ZIP_MEMBER_BYTES:
        raise ValueError(
            f"Plugin archive member {info.filename!r} exceeds {_MAX_ZIP_MEMBER_BYTES} byte limit"
        )
    chunks: list[bytes] = []
    total = 0
    with archive.open(info, "r") as fh:
        while True:
            chunk = fh.read(min(65536, _MAX_ZIP_MEMBER_BYTES - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_ZIP_MEMBER_BYTES:
                raise ValueError(
                    f"Plugin archive member {info.filename!r} exceeds "
                    f"{_MAX_ZIP_MEMBER_BYTES} byte limit"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _read_regular_file(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(f"Expected regular file: {path}")
    return path.read_bytes()


def _detect_zip_archive() -> tuple[Path, str] | None:
    loader = globals().get("__loader__")
    archive = getattr(loader, "archive", None)
    if not isinstance(archive, str) or not archive:
        return None
    archive_path = Path(archive)
    if not archive_path.is_file():
        return None
    prefix = str(getattr(loader, "prefix", "") or "").replace("\\", "/").strip("/")
    return archive_path, f"{prefix}/" if prefix else ""


def _detect_bundled_dir_root() -> Path | None:
    here = Path(__file__).resolve().parent
    bundled = here / "data"
    if (
        not bundled.is_symlink()
        and bundled.is_dir()
        and (bundled / "domains.toml").is_file()
        and (bundled / "topics").is_dir()
    ):
        return bundled
    return None


@dataclass(frozen=True)
class _KbSnapshot:
    domains: list[dict[str, Any]]
    sources: dict[str, dict[str, Any]]
    topics: list[Any]
    core_bootstrap: dict[str, str]
    profile_bootstrap: dict[str, str]
    index_db_path: Path | None = None
    index_sqlite_bytes: bytes | None = None


def _load_snapshot_from_dir(data_root: Path, model_mod: ModuleType) -> _KbSnapshot:
    if data_root.is_symlink() or not data_root.is_dir():
        raise FileNotFoundError(f"KB data directory does not exist: {data_root}")
    resolved = data_root.resolve()

    domains = model_mod.parse_domains_bytes(_read_regular_file(resolved / "domains.toml"))
    sources = model_mod.parse_sources_bytes(_read_regular_file(resolved / "sources.toml"))

    topics_dir = resolved / "topics"
    if topics_dir.is_symlink() or not topics_dir.is_dir():
        raise FileNotFoundError(f"KB topics directory missing under {resolved}")
    topic_paths = sorted(
        p
        for p in topics_dir.rglob("*.md")
        if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(resolved)
    )
    topics = [
        model_mod.parse_topic_text(
            p.read_text(encoding="utf-8"),
            p.relative_to(resolved).as_posix(),
        )
        for p in topic_paths
    ]

    boot_dir = resolved / "bootstrap"
    core_bootstrap: dict[str, str] = {}
    for fname in model_mod.CORE_BOOTSTRAP_FILES:
        fpath = boot_dir / fname
        if fpath.is_file() and not fpath.is_symlink():
            core_bootstrap[fname] = fpath.read_text(encoding="utf-8")

    profile_bootstrap: dict[str, str] = {}
    for prof in model_mod.VALID_PROFILES:
        pfile = boot_dir / "profiles" / f"{prof}.md"
        if pfile.is_file() and not pfile.is_symlink():
            profile_bootstrap[prof] = pfile.read_text(encoding="utf-8")

    db_cand = resolved / "build" / "index.sqlite"
    index_db_path = db_cand if (db_cand.is_file() and not db_cand.is_symlink()) else None
    return _KbSnapshot(
        domains=domains,
        sources=sources,
        topics=topics,
        core_bootstrap=core_bootstrap,
        profile_bootstrap=profile_bootstrap,
        index_db_path=index_db_path,
        index_sqlite_bytes=None,
    )


def _index_zip_files(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    files: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        if _is_ignored_zip_member(info.filename) or _is_zip_dir(info) or _is_zip_symlink(info):
            continue
        canon = _canonical_zip_member(info.filename)
        if canon:
            files[canon] = info
    return files


def _load_snapshot_from_zip(
    zip_path: Path,
    model_mod: ModuleType,
    prefix: str = "",
) -> _KbSnapshot:
    with zipfile.ZipFile(zip_path, "r") as archive:
        files = _index_zip_files(archive)
        data_prefix = f"{prefix}data/" if f"{prefix}data/domains.toml" in files else "data/"
        if f"{data_prefix}domains.toml" not in files:
            raise FileNotFoundError(
                f"Bundled KB data/domains.toml not found in archive {zip_path.name}"
            )
        if f"{data_prefix}sources.toml" not in files:
            raise FileNotFoundError(
                f"Bundled KB data/sources.toml not found in archive {zip_path.name}"
            )

        domains = model_mod.parse_domains_bytes(
            _read_zip_member_bounded(archive, files[f"{data_prefix}domains.toml"])
        )
        sources = model_mod.parse_sources_bytes(
            _read_zip_member_bounded(archive, files[f"{data_prefix}sources.toml"])
        )

        topics_prefix = f"{data_prefix}topics/"
        topic_members = sorted(
            name for name in files if name.startswith(topics_prefix) and name.endswith(".md")
        )
        topics = [
            model_mod.parse_topic_text(
                _read_zip_member_bounded(archive, files[member]).decode("utf-8"),
                member[len(data_prefix) :],
            )
            for member in topic_members
        ]

        core_bootstrap: dict[str, str] = {}
        for fname in model_mod.CORE_BOOTSTRAP_FILES:
            member = f"{data_prefix}bootstrap/{fname}"
            if member in files:
                core_bootstrap[fname] = _read_zip_member_bounded(archive, files[member]).decode(
                    "utf-8"
                )

        profile_bootstrap: dict[str, str] = {}
        for prof in model_mod.VALID_PROFILES:
            member = f"{data_prefix}bootstrap/profiles/{prof}.md"
            if member in files:
                profile_bootstrap[prof] = _read_zip_member_bounded(archive, files[member]).decode(
                    "utf-8"
                )

        index_member = f"{data_prefix}build/index.sqlite"
        index_bytes = (
            _read_zip_member_bounded(archive, files[index_member])
            if index_member in files
            else None
        )

    return _KbSnapshot(
        domains=domains,
        sources=sources,
        topics=topics,
        core_bootstrap=core_bootstrap,
        profile_bootstrap=profile_bootstrap,
        index_db_path=None,
        index_sqlite_bytes=index_bytes,
    )


class ReadOnlyKbStore:
    """Thread-safe, strictly read-only runtime store over bundled KB data."""

    def __init__(self, *, data_root: Path | None = None) -> None:
        self._explicit_root = data_root.resolve() if data_root is not None else None
        # Bind direct references to bundled plugin-scoped kb_core modules once on load so
        # verify_plugin_contract() audits kb_core and in-flight calls survive unload_plugin().
        self._core = _load_kb_core_modules()
        self._lock = threading.Lock()
        self._snapshot: _KbSnapshot | None = None
        self._disk_index_invalid = False
        self._bundled_mem_index_invalid = False
        self._fallback_mem_index_bytes: bytes | None = None
        self._fts5_unavailable = False
        self._can_deserialize = callable(getattr(sqlite3.Connection, "deserialize", None))

    def _get_snapshot(self) -> _KbSnapshot:
        snap = self._snapshot
        if snap is not None:
            return snap
        with self._lock:
            if self._snapshot is not None:
                return self._snapshot
            if self._explicit_root is not None:
                loaded = _load_snapshot_from_dir(self._explicit_root, self._core.model)
            else:
                # Check zipimport archive before directory lookup so a .zip plugin never
                # escapes into files sitting alongside the archive on the host filesystem.
                zip_info = _detect_zip_archive()
                if zip_info is not None:
                    loaded = _load_snapshot_from_zip(zip_info[0], self._core.model, zip_info[1])
                else:
                    dir_root = _detect_bundled_dir_root()
                    if dir_root is None:
                        raise FileNotFoundError(
                            "Bundled engine-calibration-kb data/ directory or archive not found"
                        )
                    loaded = _load_snapshot_from_dir(dir_root, self._core.model)
            self._snapshot = loaded
            return loaded

    def _validate_profile(self, profile: str) -> str:
        if profile != "all" and profile not in self._core.model.VALID_PROFILE_SET:
            valid = ", ".join(("all", *self._core.model.VALID_PROFILES))
            raise ValueError(f"Unknown profile '{profile}'. Valid: {valid}")
        return profile

    def profile_enum(self) -> list[str]:
        return ["all", *self._core.model.VALID_PROFILES]

    def calculator_enum(self) -> list[str]:
        return ["list", *sorted(self._core.calc.CALCULATORS.keys())]

    def bootstrap(self, profile: str = "all") -> str:
        prof = self._validate_profile(profile)
        snap = self._get_snapshot()
        return str(
            self._core.graph.assemble_bootstrap_from_data(
                prof,
                core_texts=snap.core_bootstrap,
                profile_texts=snap.profile_bootstrap,
                domains=snap.domains,
                topics=snap.topics,
                routing_mode="mcp",
            )
        )

    def _select_cached_index_bytes(self, snap: _KbSnapshot) -> bytes | None:
        if not self._can_deserialize:
            return None
        if snap.index_sqlite_bytes is not None and not self._bundled_mem_index_invalid:
            return snap.index_sqlite_bytes
        return self._fallback_mem_index_bytes

    def _invalidate_mem_index_bytes(self, snap: _KbSnapshot, failed_bytes: bytes) -> None:
        with self._lock:
            if snap.index_sqlite_bytes is failed_bytes:
                self._bundled_mem_index_invalid = True
            if self._fallback_mem_index_bytes is failed_bytes:
                self._fallback_mem_index_bytes = None

    def _search_with_memory_fts(
        self,
        snap: _KbSnapshot,
        query: str,
        *,
        profile: str,
        limit: int,
        expand: int,
    ) -> dict[str, Any]:
        raw_bytes = self._select_cached_index_bytes(snap)
        if raw_bytes is not None:
            try:
                with contextlib.closing(sqlite3.connect(":memory:")) as conn:
                    conn.deserialize(raw_bytes)
                    return dict(
                        self._core.query.search_topics_data(
                            snap.topics,
                            query,
                            profile=profile,
                            limit=limit,
                            expand_hops=expand,
                            conn=conn,
                        )
                    )
            except sqlite3.Error:
                self._invalidate_mem_index_bytes(snap, raw_bytes)

        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            self._core.graph.populate_fts5_index(conn, snap.topics)
            result = dict(
                self._core.query.search_topics_data(
                    snap.topics,
                    query,
                    profile=profile,
                    limit=limit,
                    expand_hops=expand,
                    conn=conn,
                )
            )
            if self._can_deserialize:
                serialize_fn = getattr(conn, "serialize", None)
                if callable(serialize_fn):
                    with contextlib.suppress(sqlite3.Error):
                        serialized = serialize_fn()
                        if isinstance(serialized, (bytes, bytearray)):
                            with self._lock:
                                self._fallback_mem_index_bytes = bytes(serialized)
            return result

    def search_topics(
        self,
        query: str,
        *,
        profile: str = "all",
        limit: int = 6,
        expand: int = 4,
    ) -> dict[str, Any]:
        prof = self._validate_profile(profile)
        snap = self._get_snapshot()
        if snap.index_db_path is not None and not self._disk_index_invalid:
            try:
                return dict(
                    self._core.query.search_topics_data(
                        snap.topics,
                        query,
                        profile=prof,
                        limit=limit,
                        expand_hops=expand,
                        db_path=snap.index_db_path,
                    )
                )
            except sqlite3.Error:
                self._disk_index_invalid = True

        if not self._fts5_unavailable:
            try:
                return self._search_with_memory_fts(
                    snap,
                    query,
                    profile=prof,
                    limit=limit,
                    expand=expand,
                )
            except sqlite3.Error:
                self._fts5_unavailable = True

        return dict(
            self._core.query.search_topics_data(
                snap.topics,
                query,
                profile=prof,
                limit=limit,
                expand_hops=expand,
            )
        )

    def get_topic(self, topic_id: str, *, level: str = "l1") -> str:
        snap = self._get_snapshot()
        return str(
            self._core.query.render_topic_markdown(snap.topics, snap.sources, topic_id, level)
        )

    def diagnose_symptom(self, symptom: str) -> dict[str, Any]:
        snap = self._get_snapshot()
        return dict(self._core.query.diagnose_symptom_data(snap.topics, symptom))

    def trace_impact(self, topic_id: str, *, depth: int = 3) -> dict[str, Any]:
        snap = self._get_snapshot()
        return dict(self._core.query.trace_impact_data(snap.topics, topic_id, max_depth=depth))

    def find_causal_path(self, from_id: str, to_id: str) -> dict[str, Any]:
        snap = self._get_snapshot()
        return dict(self._core.query.find_path_data(snap.topics, from_id, to_id))

    def list_domains(self, *, profile: str = "all") -> str:
        prof = self._validate_profile(profile)
        snap = self._get_snapshot()
        return str(self._core.query.render_domains_list(snap.domains, snap.topics, profile=prof))

    def calculate(
        self,
        calculator: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if calculator == "list":
            return {
                k: {
                    "summary": v["summary"],
                    "required": v["required"],
                    "optional": v["optional"],
                }
                for k, v in sorted(self._core.calc.CALCULATORS.items())
            }
        eff_params = {} if params is None else params
        if not isinstance(eff_params, dict):
            raise TypeError("params must be a JSON object.")
        return dict(self._core.calc.run_calculator(calculator, eff_params))


__all__ = [
    "ReadOnlyKbStore",
]
