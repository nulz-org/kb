"""Resolve, auto-increment, and validate SemVer release tags without editing tracked files."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]

DEV_PLACEHOLDER_VERSION = "0.0.0"
BUMP_MODES: tuple[str, ...] = ("rc", "patch", "minor", "major")
INITIAL_RELEASE_DEFAULTS: Mapping[str, str] = {
    "rc": "1.0.0-rc.1",
    "patch": "1.0.0",
    "minor": "1.0.0",
    "major": "1.0.0",
}

SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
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


@dataclass(frozen=True)
class SemVer:
    """Strict SemVer 2.0.0 version representation with total ordering."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: str = ""

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    @property
    def canonical(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            return f"{base}-{'.'.join(self.prerelease)}"
        return base

    def __str__(self) -> str:
        return self.canonical

    def sort_key(self) -> tuple[int, int, int, int, tuple[tuple[int, int, str], ...]]:
        if not self.prerelease:
            return (self.major, self.minor, self.patch, 1, ())
        pre_key: list[tuple[int, int, str]] = []
        for ident in self.prerelease:
            if ident.isdigit():
                pre_key.append((0, int(ident), ""))
            else:
                pre_key.append((1, 0, ident))
        return (self.major, self.minor, self.patch, 0, tuple(pre_key))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self.sort_key() == other.sort_key()

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self.sort_key() < other.sort_key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self.sort_key() <= other.sort_key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self.sort_key() > other.sort_key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self.sort_key() >= other.sort_key()

    def __hash__(self) -> int:
        return hash(self.sort_key())


@dataclass(frozen=True)
class ReleaseMeta:
    """Resolved SemVer release metadata for CI workflows."""

    version: str
    tag: str
    prerelease: bool


def parse_semver(raw: str) -> SemVer:
    """Parse a SemVer 2.0.0 string (with optional single leading ``v``)."""
    if not isinstance(raw, str):
        raise TypeError(f"version must be a string, got {type(raw).__name__}")
    cleaned = raw.strip().removeprefix("v")
    match = SEMVER_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(f"invalid SemVer version: {raw!r}")
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3))
    pre_raw = match.group(4) or ""
    build = match.group(5) or ""
    pre_parts: tuple[str, ...] = ()
    if pre_raw:
        parts = tuple(str(seg) for seg in pre_raw.split("."))
        for ident in parts:
            if ident.isdigit() and len(ident) > 1 and ident.startswith("0"):
                raise ValueError(
                    f"invalid SemVer prerelease numeric identifier with leading zero: {raw!r}"
                )
        pre_parts = parts
    return SemVer(major=major, minor=minor, patch=patch, prerelease=pre_parts, build=build)


def validate_release_version(raw: str) -> SemVer:
    """Parse a release version/tag, rejecting build metadata, dev 0.0.0, and non-SemVer strings."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("release version must be non-empty")
    parsed = parse_semver(cleaned)
    if parsed.build:
        raise ValueError(f"release tag/version must not include build metadata: {raw!r}")
    if (parsed.major, parsed.minor, parsed.patch) == (0, 0, 0):
        raise ValueError(f"release tag/version must not use dev placeholder 0.0.0: {raw!r}")
    return parsed


def _run_git(args: Sequence[str], *, repo_root: Path) -> subprocess.CompletedProcess[str]:
    git_exe = shutil.which("git")
    if git_exe is None:
        raise RuntimeError("git executable not found on PATH")
    clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_ENV_VARS}
    return subprocess.run(  # noqa: S603
        [git_exe, *args],
        cwd=repo_root,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )


def list_semver_tags(repo_root: Path = ROOT) -> list[tuple[str, SemVer]]:
    """Return all valid canonical ``v<semver>`` tags in ``repo_root``."""
    completed = _run_git(["tag", "-l", "v*"], repo_root=repo_root)
    if completed.returncode != 0:
        raise RuntimeError(f"git tag failed: {completed.stderr.strip()}")
    tags: list[tuple[str, SemVer]] = []
    for line in completed.stdout.splitlines():
        tag = line.strip()
        if not tag or not tag.startswith("v"):
            continue
        try:
            ver = validate_release_version(tag)
        except ValueError:
            continue
        if tag == f"v{ver.canonical}":
            tags.append((tag, ver))
    return tags


def _bump_rc(latest: SemVer) -> str:
    if (
        len(latest.prerelease) == 2  # noqa: PLR2004
        and latest.prerelease[0] == "rc"
        and latest.prerelease[1].isdigit()
    ):
        next_rc = int(latest.prerelease[1]) + 1
        return f"{latest.major}.{latest.minor}.{latest.patch}-rc.{next_rc}"
    if latest.is_prerelease:
        candidate = f"{latest.major}.{latest.minor}.{latest.patch}-rc.1"
        if parse_semver(candidate) > latest:
            return candidate
    return f"{latest.major}.{latest.minor}.{latest.patch + 1}-rc.1"


def compute_bumped_version(latest: SemVer | None, bump: str) -> str:
    """Compute the next strictly newer SemVer string from ``latest`` and ``bump``."""
    mode = bump.strip().lower()
    if mode not in BUMP_MODES:
        raise ValueError(f"unsupported bump mode {bump!r}; expected one of {', '.join(BUMP_MODES)}")
    if latest is None:
        return INITIAL_RELEASE_DEFAULTS[mode]
    if mode == "rc":
        return _bump_rc(latest)
    if mode == "patch":
        patch_num = latest.patch if latest.is_prerelease else latest.patch + 1
        return f"{latest.major}.{latest.minor}.{patch_num}"
    if mode == "minor":
        return f"{latest.major}.{latest.minor + 1}.0"
    return f"{latest.major + 1}.0.0"


def _existing_tag_state(tag: str, *, repo_root: Path) -> tuple[bool, str]:
    exists = _run_git(
        ["rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"],
        repo_root=repo_root,
    )
    if exists.returncode != 0:
        return False, ""
    commit = _run_git(
        ["rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"],
        repo_root=repo_root,
    )
    if commit.returncode != 0:
        return True, ""
    return True, commit.stdout.strip()


def resolve_release_metadata(  # noqa: PLR0913
    *,
    ref_type: str = "",
    ref_name: str = "",
    input_tag: str = "",
    bump: str = "",
    head_sha: str = "",
    repo_root: Path = ROOT,
) -> ReleaseMeta:
    """Resolve release version, tag, and prerelease flag from git tag or workflow inputs."""
    if input_tag.strip():
        ver = validate_release_version(input_tag)
        version = ver.canonical
        tag = f"v{version}"
    elif ref_type == "tag":
        if not ref_name.startswith("v"):
            raise ValueError(f"release tag must start with 'v': {ref_name!r}")
        ver = validate_release_version(ref_name)
        expected_tag = f"v{ver.canonical}"
        if ref_name != expected_tag:
            raise ValueError(f"non-canonical release tag {ref_name!r}; expected {expected_tag!r}")
        version = ver.canonical
        tag = expected_tag
    elif bump.strip():
        tags = list_semver_tags(repo_root)
        latest = max((ver for _name, ver in tags), default=None)
        version = compute_bumped_version(latest, bump)
        tag = f"v{version}"
    else:
        raise ValueError("Provide either an explicit tag or a bump mode (rc, patch, minor, major).")

    if head_sha:
        tag_exists, existing_commit = _existing_tag_state(tag, repo_root=repo_root)
        if tag_exists and existing_commit != head_sha:
            target_desc = existing_commit or "<non-commit object>"
            raise ValueError(f"Tag {tag} already points to {target_desc} instead of {head_sha}")

    return ReleaseMeta(
        version=version,
        tag=tag,
        prerelease=parse_semver(version).is_prerelease,
    )


def _cmd_resolve(args: argparse.Namespace) -> int:
    meta = resolve_release_metadata(
        ref_type=args.ref_type,
        ref_name=args.ref_name,
        input_tag=args.input_tag,
        bump=args.bump,
        head_sha=args.head_sha,
        repo_root=Path(args.repo_root),
    )
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as handle:
            handle.write(f"version={meta.version}\n")
            handle.write(f"tag={meta.tag}\n")
            handle.write(f"prerelease={'true' if meta.prerelease else 'false'}\n")
    print(
        json.dumps(
            {
                "version": meta.version,
                "tag": meta.tag,
                "prerelease": meta.prerelease,
            }
        )
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    res = sub.add_parser("resolve", help="Resolve SemVer release version and tag")
    res.add_argument("--ref-type", default="")
    res.add_argument("--ref-name", default="")
    res.add_argument("--input-tag", default="")
    res.add_argument("--bump", default="")
    res.add_argument("--head-sha", default="")
    res.add_argument("--repo-root", default=str(ROOT))
    res.add_argument("--github-output", default="")
    res.set_defaults(handler=_cmd_resolve)

    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"release_version: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
