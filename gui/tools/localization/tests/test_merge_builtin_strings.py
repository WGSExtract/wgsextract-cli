"""BuiltinString locale merges preserve assignments and reject true conflicts."""

import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
LOCALES = ROOT / "gui/resources/BuiltinStrings"


class BuiltinStringsMergeTests(unittest.TestCase):
    def test_distinct_keys_merge(self) -> None:
        self.check_merge("distinct keys")

    def test_same_key_conflict(self) -> None:
        self.check_merge("same key")

    def test_unsupported_toml_conflicts(self) -> None:
        self.check_merge("unsupported TOML")

    def check_merge(self, case: str) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.merge_catalogues(Path(directory), case)

    def merge_catalogues(self, tmp_path: Path, case: str) -> None:
        def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    *args,
                ],
                cwd=tmp_path,
                capture_output=True,
                text=True,
                check=check,
            )

        git("init", "--initial-branch=base")
        driver = f"{json.dumps(sys.executable)} {json.dumps(str(ROOT / 'scripts/merge_builtin_strings.py'))} %O %A %B"
        git("config", "merge.builtin-strings.driver", driver)
        (tmp_path / ".gitattributes").write_bytes(
            (ROOT / ".gitattributes").read_bytes()
        )
        paths = [
            tmp_path / locale.relative_to(ROOT)
            for locale in sorted(LOCALES.glob("strings.*.toml"))
        ]
        paths[0].parent.mkdir(parents=True)
        for file in paths:
            file.write_text(
                '"job.before" = "Before"\n"job.zzz" = "Last"\n', encoding="utf-8"
            )
        git("add", ".")
        git("commit", "-m", "base catalogues")
        branches = {
            "first": '"job.first" = "First"  # i18n-source-hash:12345678',
            "second": '"job.second" = "Second"  # i18n-source-hash:87654321',
        }
        if case == "same key":
            branches["second"] = '"job.first" = "Second"'
        elif case == "unsupported TOML":
            branches["second"] = '"job.second" = """\nSecond\n"""'
        for branch, line in branches.items():
            git("switch", "-c", branch, "base")
            for file in paths:
                file.write_text(
                    f'"job.before" = "Before"\n{line}\n"job.zzz" = "Last"\n',
                    encoding="utf-8",
                )
            git("commit", "-am", f"add {branch} translation")
        git("switch", "first")
        result = git("merge", "--no-edit", "second", check=False)
        if case == "distinct keys":
            self.assertEqual(result.returncode, 0, result.stderr)
            for file in paths:
                merged = file.read_text(encoding="utf-8")
                assert tomllib.loads(merged) == {
                    "job.before": "Before",
                    "job.first": "First",
                    "job.zzz": "Last",
                    "job.second": "Second",
                }
                assert all(line in merged for line in branches.values())
        else:
            self.assertEqual(result.returncode, 1)
            self.assertIn("BuiltinStrings merge refused:", result.stderr)
            assert len(
                git("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
            ) == len(paths)
