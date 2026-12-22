"""Tests for scripts/check_file_limits.py."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_file_limits as fl


def _write_lines(path: Path, count: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x = 1\n" * count, encoding="utf-8")


def _write_pyproject(root: Path, max_lines: int = 10, test_max_lines: int = 20) -> None:
    (root / "pyproject.toml").write_text(
        "[tool.file_limits]\n"
        f"max_lines = {max_lines}\n"
        f"test_max_lines = {test_max_lines}\n"
        'exclude = [".git", ".venv", "build", "generated/skip.py"]\n',
        encoding="utf-8",
    )


class FileLimitsTests(unittest.TestCase):
    def test_walk_fallback_enforces_prod_and_test_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_pyproject(root, max_lines=5, test_max_lines=10)
            _write_lines(root / "tools" / "ok.py", 5)
            _write_lines(root / "tools" / "too_big.py", 6)
            _write_lines(root / "tests" / "test_ok.py", 10)
            _write_lines(root / "tests" / "test_too_big.py", 11)
            _write_lines(root / "build" / "ignored.py", 100)
            _write_lines(root / "generated" / "skip.py", 100)

            cfg = fl.load_config(root / "pyproject.toml")
            discovered = fl.discover_python_files(root, cfg.exclude)
            self.assertEqual(
                [p.as_posix() for p in discovered],
                [
                    "tests/test_ok.py",
                    "tests/test_too_big.py",
                    "tools/ok.py",
                    "tools/too_big.py",
                ],
            )

            violations = fl.check_files(root, cfg)
            self.assertEqual(
                [(v.path.as_posix(), v.lines, v.limit, v.kind) for v in violations],
                [
                    ("tests/test_too_big.py", 11, 10, "test"),
                    ("tools/too_big.py", 6, 5, "prod"),
                ],
            )
            self.assertEqual(fl.main(["--root", str(root)]), 1)
            self.assertEqual(fl.main(["--root", str(root), "tools/ok.py"]), 0)

    def test_git_discovery_respects_gitignore_and_untracked(self) -> None:
        git_bin = shutil.which("git")
        if git_bin is None:
            self.skipTest("git is not installed")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run([git_bin, "init", "-q"], cwd=root, check=True)
            _write_pyproject(root, max_lines=5, test_max_lines=10)
            (root / ".gitignore").write_text("ignored_dir/\n*.gen.py\n", encoding="utf-8")

            _write_lines(root / "tools" / "tracked.py", 4)
            _write_lines(root / "tools" / "untracked_big.py", 7)
            _write_lines(root / "ignored_dir" / "huge.py", 50)
            _write_lines(root / "tools" / "auto.gen.py", 50)

            subprocess.run([git_bin, "add", "tools/tracked.py", ".gitignore"], cwd=root, check=True)

            cfg = fl.load_config(root / "pyproject.toml")
            discovered = fl.discover_python_files(root, cfg.exclude)
            self.assertEqual(
                [p.as_posix() for p in discovered],
                ["tools/tracked.py", "tools/untracked_big.py"],
            )

            violations = fl.check_files(root, cfg)
            self.assertEqual(
                [(v.path.as_posix(), v.lines, v.limit, v.kind) for v in violations],
                [("tools/untracked_big.py", 7, 5, "prod")],
            )

    def test_config_validation_rejects_invalid_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                fl.load_config(root / "pyproject.toml")

            (root / "pyproject.toml").write_text(
                "[tool.file_limits]\nmax_lines = true\ntest_max_lines = 10\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                fl.load_config(root / "pyproject.toml")


if __name__ == "__main__":
    unittest.main()
