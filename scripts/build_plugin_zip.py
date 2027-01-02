"""Build a self-contained distribution archive for the ``nulz.kb`` studio plugin.

Produces:
- ``nulz-plugin-kb-v<version>.zip``
- ``SHA256SUMS.txt``

Enforces ``nulz studio`` ``PluginHost`` archive safety limits (<= 4096 members,
<= 32 MiB uncompressed, no symlinks, deterministic paths and timestamps) and
bundles pre-compiled KB artifacts (``bootstrap/``, ``topics/``, ``build/`` including
a fresh read-only-safe SQLite FTS5 ``index.sqlite``).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from kb_core import _kb_graph, _kb_model  # noqa: E402

MAX_ZIP_MEMBERS = 4096
MAX_ZIP_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
DETERMINISTIC_ZIP_DATE = (2025, 1, 1, 0, 0, 0)

PLUGIN_ROOT_FILES: tuple[str, ...] = (
    "plugin.toml",
    "plugin.py",
    "kb_store.py",
    "mcp_ext.py",
    "README.md",
)

KB_CORE_MODULES: tuple[str, ...] = (
    "__init__.py",
    "_kb_model.py",
    "_kb_graph.py",
    "_kb_query.py",
    "_calc_fuel.py",
    "calc.py",
)

COMPILED_BUILD_FILES: tuple[str, ...] = (
    "GRAPH_REPORT.md",
    "graph.json",
    "tree.json",
)

_ALLOWED_PLUGIN_IMPORTS: frozenset[str] = frozenset(sys.stdlib_module_names) | {"nulz_studio_sdk"}
_ALLOWED_CORE_IMPORTS: frozenset[str] = frozenset(sys.stdlib_module_names)

_SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_TOML_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_TOML_VERSION_RE = re.compile(r"""^(\s*version\s*=\s*)(?:"[^"]*"|'[^']*')(\s*(?:#.*)?)$""")


@dataclass(frozen=True)
class BuildSummary:
    zip_path: Path
    checksums_path: Path
    version: str
    sha256: str
    file_count: int
    uncompressed_bytes: int
    compressed_bytes: int


def _normalize_semver(raw: str) -> str:
    """Validate and canonicalize a SemVer 2.0.0 version (no build metadata)."""
    cleaned = raw.strip().removeprefix("v")
    match = _SEMVER_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(f"invalid SemVer version: {raw!r}")
    pre_raw = match.group(4) or ""
    if pre_raw:
        for ident in pre_raw.split("."):
            if ident.isdigit() and len(ident) > 1 and ident.startswith("0"):
                raise ValueError(
                    f"invalid SemVer prerelease numeric identifier with leading zero: {raw!r}"
                )
    return cleaned


def _stamp_plugin_toml_version(toml_text: str, version: str) -> str:
    """Rewrite ``version = "..."`` strictly inside ``[plugin]`` and verify round-trip TOML."""
    lines = toml_text.splitlines(keepends=True)
    in_plugin_table = False
    replaced = False
    out: list[str] = []
    for line in lines:
        section = _TOML_SECTION_RE.match(line)
        if section is not None:
            in_plugin_table = section.group(1).strip() == "plugin"
            out.append(line)
            continue
        if in_plugin_table and not replaced:
            stripped_nl = line.rstrip("\r\n")
            newline = line[len(stripped_nl) :]
            ver_match = _TOML_VERSION_RE.match(stripped_nl)
            if ver_match is not None:
                out.append(f'{ver_match.group(1)}"{version}"{ver_match.group(2)}{newline}')
                replaced = True
                continue
        out.append(line)
    if not replaced:
        raise ValueError("plugin.toml is missing [plugin].version assignment")
    updated = "".join(out)
    parsed = tomllib.loads(updated)
    actual = str((parsed.get("plugin") or {}).get("version") or "").strip()
    if actual != version:
        raise ValueError(
            f"stamped plugin.toml version mismatch: expected {version!r}, got {actual!r}"
        )
    return updated


def _is_type_checking_guard(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _iter_runtime_nodes(node: ast.AST) -> list[ast.AST]:
    """Return AST nodes excluding ``if TYPE_CHECKING:`` branches."""
    out: list[ast.AST] = []
    stack: list[ast.AST] = [node]
    while stack:
        cur = stack.pop()
        out.append(cur)
        if isinstance(cur, ast.If) and _is_type_checking_guard(cur.test):
            stack.extend(cur.orelse)
            continue
        stack.extend(ast.iter_child_nodes(cur))
    return out


def _require_self_contained_source(
    label: str,
    source_text: str,
    *,
    depth: int = 0,
    allow_sdk: bool = True,
) -> bytes:
    """Fail closed via AST if a bundled module has disallowed top-level or escaping imports."""
    allowed = _ALLOWED_PLUGIN_IMPORTS if allow_sdk else _ALLOWED_CORE_IMPORTS
    tree = ast.parse(source_text, filename=label)
    for node in _iter_runtime_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in allowed:
                    raise ValueError(
                        f"bundled {label}:{node.lineno} contains disallowed import {alias.name!r}"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level > depth + 1:
                raise ValueError(
                    f"bundled {label}:{node.lineno} relative import escapes bundle root "
                    f"(level={node.level}, module={node.module!r})"
                )
            if node.level == 0 and node.module is not None:
                root = node.module.split(".", 1)[0]
                if root not in allowed:
                    raise ValueError(
                        f"bundled {label}:{node.lineno} contains disallowed import "
                        f"from {node.module!r}"
                    )
    return source_text.encode("utf-8")


def _read_plugin_meta(plugin_dir: Path) -> tuple[str, str, str]:
    raw = tomllib.loads((plugin_dir / "plugin.toml").read_text(encoding="utf-8"))
    plugin_tbl = raw.get("plugin", {})
    plugin_id = str(plugin_tbl.get("id") or "").strip()
    plugin_name = str(plugin_tbl.get("name") or "").strip()
    ver = str(plugin_tbl.get("version") or "").strip()
    if not plugin_id:
        raise ValueError("plugin.toml is missing [plugin].id")
    if not plugin_name:
        raise ValueError("plugin.toml is missing [plugin].name")
    if not ver:
        raise ValueError("plugin.toml is missing [plugin].version")
    return plugin_id, plugin_name, ver


def _build_pack_toml(*, pack_id: str, pack_name: str, version: str) -> bytes:
    lines = [
        "[pack]",
        f"id = {json.dumps(pack_id)}",
        f"name = {json.dumps(pack_name)}",
        f"version = {json.dumps(version)}",
        'schema_version = "1.0"',
        "",
        "[pack.assets]",
        'domains = "domains.toml"',
        'sources = "sources.toml"',
        'bootstrap = "bootstrap"',
        'topics = "topics"',
        'build = "build"',
        'graph = "build/graph.json"',
        'graph_report = "build/GRAPH_REPORT.md"',
        'tree = "build/tree.json"',
        'index_sqlite = "build/index.sqlite"',
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _collect_plugin_root_entries(
    plugin_dir: Path,
    *,
    ver: str,
    override_version: bool,
) -> list[tuple[str, bytes]]:
    entries: list[tuple[str, bytes]] = []
    for rel_name in PLUGIN_ROOT_FILES:
        src = plugin_dir / rel_name
        if src.is_symlink() or not src.is_file():
            raise FileNotFoundError(f"required plugin file missing or symlink: {src}")
        raw_bytes = src.read_bytes()
        if rel_name.endswith(".py"):
            raw_bytes = _require_self_contained_source(
                rel_name,
                raw_bytes.decode("utf-8"),
                depth=0,
                allow_sdk=True,
            )
        if rel_name == "plugin.toml" and override_version:
            raw_text = _stamp_plugin_toml_version(raw_bytes.decode("utf-8"), ver)
            raw_bytes = raw_text.encode("utf-8")
        entries.append((rel_name, raw_bytes))
    return entries


def _collect_kb_core_entries(repo_root: Path) -> list[tuple[str, bytes]]:
    core_dir = repo_root / "tools" / "kb_core"
    if core_dir.is_symlink() or not core_dir.is_dir():
        raise FileNotFoundError(f"tools/kb_core directory not found under {repo_root}")
    entries: list[tuple[str, bytes]] = []
    for mod_name in KB_CORE_MODULES:
        src = core_dir / mod_name
        if src.is_symlink() or not src.is_file():
            raise FileNotFoundError(f"required kb_core module missing: {src}")
        payload = _require_self_contained_source(
            f"kb_core/{mod_name}",
            src.read_text(encoding="utf-8"),
            depth=1,
            allow_sdk=False,
        )
        entries.append((f"kb_core/{mod_name}", payload))
    return entries


def _collect_markdown_tree(base_dir: Path, zip_prefix: str) -> list[tuple[str, bytes]]:
    if base_dir.is_symlink() or not base_dir.is_dir():
        raise FileNotFoundError(f"required KB directory missing or symlink: {base_dir}")
    entries: list[tuple[str, bytes]] = []
    for path in sorted(base_dir.rglob("*.md")):
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"unsafe symlink or non-file under {base_dir}: {path}")
        rel = path.relative_to(base_dir).as_posix()
        entries.append((f"{zip_prefix}/{rel}", path.read_bytes()))
    if not entries:
        raise ValueError(f"no Markdown files found under {base_dir}")
    return entries


def _collect_compiled_build_entries(
    repo_root: Path,
    domains: list[dict[str, object]],
    topics: list[_kb_model.Topic],
) -> list[tuple[str, bytes]]:
    graph_obj, report_md, tree_obj = _kb_graph.compile_graph_data(domains, topics)
    expected = {
        "graph.json": (json.dumps(graph_obj, indent=2, ensure_ascii=True) + "\n").encode("utf-8"),
        "GRAPH_REPORT.md": report_md.encode("utf-8"),
        "tree.json": (json.dumps(tree_obj, indent=2, ensure_ascii=True) + "\n").encode("utf-8"),
    }
    build_dir = repo_root / "build"
    entries: list[tuple[str, bytes]] = []
    for fname in COMPILED_BUILD_FILES:
        fpath = build_dir / fname
        if fpath.is_symlink() or not fpath.is_file():
            raise FileNotFoundError(
                f"missing compiled artifact build/{fname} (run `python3 tools/kb.py build`)"
            )
        raw = fpath.read_bytes()
        if raw != expected[fname]:
            raise ValueError(
                f"stale compiled artifact build/{fname} (run `python3 tools/kb.py build`)"
            )
        entries.append((f"data/build/{fname}", raw))

    index_bytes = _kb_graph.build_sqlite_index_bytes(topics)
    entries.append(("data/build/index.sqlite", index_bytes))
    return entries


def _collect_kb_data_entries(
    repo_root: Path,
    *,
    pack_id: str,
    pack_name: str,
    ver: str,
) -> list[tuple[str, bytes]]:
    entries: list[tuple[str, bytes]] = [
        ("data/pack.toml", _build_pack_toml(pack_id=pack_id, pack_name=pack_name, version=ver))
    ]
    for fname in ("domains.toml", "sources.toml"):
        src = repo_root / fname
        if src.is_symlink() or not src.is_file():
            raise FileNotFoundError(f"required KB manifest missing or symlink: {src}")
        entries.append((f"data/{fname}", src.read_bytes()))

    entries.extend(_collect_markdown_tree(repo_root / "bootstrap", "data/bootstrap"))
    entries.extend(_collect_markdown_tree(repo_root / "topics", "data/topics"))

    domains = _kb_model.load_domains(repo_root)
    topics = _kb_model.load_topics(repo_root)
    entries.extend(_collect_compiled_build_entries(repo_root, domains, topics))
    return entries


def _write_deterministic_zip(zip_path: Path, entries: list[tuple[str, bytes]]) -> int:
    entries.sort(key=lambda item: item[0])
    seen: set[str] = set()
    for name, _payload in entries:
        if name in seen:
            raise ValueError(f"duplicate archive member: {name!r}")
        seen.add(name)

    total_files = len(entries)
    total_uncompressed = sum(len(payload) for _name, payload in entries)
    if total_files > MAX_ZIP_MEMBERS:
        raise ValueError(
            f"archive member count {total_files} exceeds PluginHost limit {MAX_ZIP_MEMBERS}"
        )
    if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
        raise ValueError(
            f"archive uncompressed size {total_uncompressed} bytes exceeds "
            f"PluginHost limit {MAX_ZIP_UNCOMPRESSED_BYTES} bytes"
        )
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for arcname, payload in entries:
            info = zipfile.ZipInfo(filename=arcname, date_time=DETERMINISTIC_ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            zf.writestr(info, payload)
    return total_uncompressed


def build_plugin_archive(
    *,
    output_dir: Path | str,
    plugin_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    version: str | None = None,
) -> BuildSummary:
    """Package ``nulz.kb`` into ``nulz-plugin-kb-v<version>.zip`` + ``SHA256SUMS.txt``."""
    rroot = Path(repo_root).resolve() if repo_root is not None else ROOT
    pdir = Path(plugin_dir).resolve() if plugin_dir is not None else (rroot / "plugin")
    plugin_id, plugin_name, toml_ver = _read_plugin_meta(pdir)
    raw_ver = toml_ver if version is None else version
    ver = _normalize_semver(raw_ver)

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_name = f"nulz-plugin-kb-v{ver}.zip"
    zip_path = out_dir / zip_name
    checksums_path = out_dir / "SHA256SUMS.txt"

    entries: list[tuple[str, bytes]] = []
    entries.extend(
        _collect_plugin_root_entries(pdir, ver=ver, override_version=version is not None)
    )
    entries.extend(_collect_kb_core_entries(rroot))
    entries.extend(
        _collect_kb_data_entries(rroot, pack_id=plugin_id, pack_name=plugin_name, ver=ver)
    )

    total_uncompressed = _write_deterministic_zip(zip_path, entries)
    digest = _sha256_file(zip_path)
    checksums_path.write_text(f"{digest}  {zip_name}\n", encoding="ascii")

    return BuildSummary(
        zip_path=zip_path,
        checksums_path=checksums_path,
        version=ver,
        sha256=digest,
        file_count=len(entries),
        uncompressed_bytes=total_uncompressed,
        compressed_bytes=zip_path.stat().st_size,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the self-contained nulz.kb external plugin archive and SHA256SUMS.txt."
    )
    parser.add_argument(
        "--output",
        "-o",
        default="dist/plugin",
        help="Output directory for nulz-plugin-kb-v<version>.zip and SHA256SUMS.txt",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Override plugin version (defaults to [plugin].version in plugin/plugin.toml)",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Path to the kb repository root (auto-detected by default)",
    )
    args = parser.parse_args(argv)

    summary = build_plugin_archive(
        output_dir=args.output,
        repo_root=args.repo_root,
        version=args.version,
    )
    print(f"Built {summary.zip_path}")
    print(f"  Version:      {summary.version}")
    print(f"  Files:        {summary.file_count} / {MAX_ZIP_MEMBERS}")
    print(
        f"  Uncompressed: {summary.uncompressed_bytes:,} B "
        f"({summary.uncompressed_bytes / (1024 * 1024):.2f} MiB / 32.00 MiB)"
    )
    print(
        f"  Compressed:   {summary.compressed_bytes:,} B "
        f"({summary.compressed_bytes / (1024 * 1024):.2f} MiB)"
    )
    print(f"  SHA-256:      {summary.sha256}")
    print(f"  Checksums:    {summary.checksums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
