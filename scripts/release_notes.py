"""Write GitHub Release notes and SHA256SUMS.txt for versioned nulz kb releases."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from release_version import validate_release_version  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[1]

HEADINGS = ("Features", "Fixes", "KB Content and Refactoring", "Docs, CI, and other changes")
COMMIT_TYPES = {
    "feat": HEADINGS[0],
    "fix": HEADINGS[1],
    "perf": HEADINGS[1],
    "refactor": HEADINGS[2],
    "kb": HEADINGS[2],
}
CONVENTIONAL_SUBJECT = re.compile(r"^([a-z]+)(?:\(([^()]+)\))?!?: (.+)$")
_GIT_REPO_ENV_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
)


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_REPO_ENV_VARS}


def _git_bin() -> str:
    return shutil.which("git") or "git"


def git(root: Path | str, *arguments: str) -> str:
    return subprocess.check_output(  # noqa: S603
        [_git_bin(), *arguments], cwd=root, env=_clean_git_env(), encoding="utf-8"
    ).strip()


def _previous_matching_tag(
    root: Path | str,
    commit: str,
    pattern: str,
    *,
    extra_exclusions: Sequence[str] = (),
) -> str | None:
    current_tags = [
        tag
        for tag in git(root, "tag", "--list", pattern, "--points-at", commit).splitlines()
        if tag
    ]
    exclusions = [f"--exclude={tag}" for tag in dict.fromkeys((*current_tags, *extra_exclusions))]
    result = subprocess.run(  # noqa: S603
        [
            _git_bin(),
            "describe",
            "--tags",
            "--first-parent",
            "--abbrev=0",
            f"--match={pattern}",
            *exclusions,
            commit,
        ],
        cwd=root,
        env=_clean_git_env(),
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    tag = result.stdout.strip()
    return tag if result.returncode == 0 and tag else None


def previous_release_tag(
    root: Path | str,
    commit: str,
    *,
    include_prereleases: bool = True,
) -> str | None:
    """Return the nearest ancestor canonical ``v*.*.*`` tag."""
    all_v_tags = [tag for tag in git(root, "tag", "--list", "v*.*.*").splitlines() if tag]
    excluded_v_tags: list[str] = []
    for tag in all_v_tags:
        try:
            ver = validate_release_version(tag)
        except ValueError:
            excluded_v_tags.append(tag)
        else:
            if tag != f"v{ver.canonical}" or (not include_prereleases and ver.is_prerelease):
                excluded_v_tags.append(tag)
    return _previous_matching_tag(root, commit, "v*.*.*", extra_exclusions=excluded_v_tags)


def markdown(text: str) -> str:
    return re.sub(r"([\\`*_\[\]~])", r"\\\1", escape(text, quote=False))


def expected_artifacts(version: str) -> dict[str, str]:
    """Return the versioned release artifact labels and filenames for ``version``."""
    ver = validate_release_version(version).canonical
    return {
        f"nulz kb Studio Plugin (v{ver})": f"nulz-plugin-kb-v{ver}.zip",
    }


def write_release_notes(
    assets: Path,
    output: Path,
    *,
    version: str,
    revision: str = "HEAD",
    root: Path | str = ROOT,
) -> Path:
    """Write ASCII Markdown release notes to ``output`` and ``SHA256SUMS.txt`` inside ``assets``."""
    assets = Path(assets)
    output = Path(output)
    parsed_ver = validate_release_version(version)
    ver = parsed_ver.canonical
    commit = git(root, "rev-parse", "--verify", f"{revision}^{{commit}}")
    previous = previous_release_tag(root, commit, include_prereleases=parsed_ver.is_prerelease)

    artifact_rows: list[str] = []
    checksums: list[str] = []
    for label, filename in expected_artifacts(ver).items():
        artifact_path = assets / filename
        if not artifact_path.is_file():
            raise FileNotFoundError(f"missing expected release artifact: {artifact_path}")
        with artifact_path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        artifact_rows.append(f"| {label} | `{filename}` | `{digest}` |")
        checksums.append(f"{digest}  {filename}")

    lines: list[str] = [
        f"# nulz kb v{ver}",
        "",
        f"Build from commit `{commit}`.",
        "",
    ]
    if previous is not None:
        lines.extend([f"Changes since `{previous}`.", ""])
        history = [f"{previous}..{commit}"]
    else:
        lines.extend(["Up to 20 recent commits.", ""])
        history = ["--max-count=20", commit]

    groups: dict[str, list[str]] = {heading: [] for heading in HEADINGS}
    for entry in git(root, "log", "--format=%h%x09%s", *history).splitlines():
        if not entry.strip():
            continue
        short, _, subject = entry.partition("\t")
        heading = HEADINGS[-1]
        if match := CONVENTIONAL_SUBJECT.fullmatch(subject):
            kind, scope, subject = match.groups()
            heading = COMMIT_TYPES.get(kind, heading)
            subject = f"**{markdown(scope)}** - {markdown(subject)}" if scope else markdown(subject)
        else:
            subject = markdown(subject)
        groups[heading].append(f"- {subject} (`{short}`)")
    for heading, entries in groups.items():
        if entries:
            lines.extend([f"## {heading}", "", *entries, ""])
    lines.extend(
        [
            "## Artifacts",
            "",
            "| Artifact | File | SHA-256 |",
            "| --- | --- | --- |",
            *artifact_rows,
            "",
            "The checksums are also available in `SHA256SUMS.txt`.",
        ]
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    checksum_path = assets / "SHA256SUMS.txt"
    checksum_path.write_text("\n".join(checksums) + "\n", encoding="ascii")
    return checksum_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--version", required=True, help="Release SemVer version (e.g. 1.0.0)")
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    write_release_notes(args.assets, args.output, version=args.version, revision=args.commit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
