from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_next_size import check_sizes, main  # noqa: E402


class NextSizeTests(unittest.TestCase):
    def _setup_tree(
        self, root: Path, files: dict[str, int], baseline: dict[str, int]
    ) -> Path:
        for name, lines in files.items():
            file = root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"// example\r\n" * lines)
        ceilings = root / "baseline.json"
        ceilings.write_text(json.dumps(baseline), encoding="utf-8")
        return ceilings

    def report(
        self,
        files: dict[str, int],
        baseline: dict[str, int],
        *,
        tighten: bool = False,
    ) -> tuple[int, str, dict[str, int]]:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            ceilings = self._setup_tree(root, files, baseline)
            output = io.StringIO()
            with redirect_stdout(output):
                status = check_sizes(root, ceilings, tighten=tighten)
            updated = json.loads(ceilings.read_text(encoding="utf-8"))
            return status, output.getvalue(), updated

    def test_large_sources_warn_but_generated_files_do_not_count(self) -> None:
        code, report, _ = self.report(
            {"src/View.svelte": 601, "dist/bundle.ts": 999}, {}
        )
        self.assertEqual(code, 0)
        self.assertIn("src/View.svelte: next_size_warning", report)
        self.assertNotIn("dist/bundle.ts", report)

    def test_new_large_sources_and_legacy_growth_fail(self) -> None:
        code, report, _ = self.report(
            {"src/New.ts": 801, "src/Legacy.svelte": 851}, {"src/Legacy.svelte": 850}
        )
        self.assertEqual(code, 1)
        self.assertIn("src/New.ts: next_size_exceeded", report)
        self.assertIn("src/Legacy.svelte: next_size_exceeded", report)

    def test_stale_legacy_ceilings_warn_without_failing(self) -> None:
        code, report, updated = self.report(
            {"src/Legacy.svelte": 849, "src/Small.ts": 800},
            {
                "src/Legacy.svelte": 850,
                "src/Small.ts": 850,
                "src/Deleted.ts": 820,
            },
        )
        self.assertEqual(code, 0)
        self.assertIn("next_size_stale_baseline: lower the ceiling to 849", report)
        self.assertIn(
            "src/Small.ts: next_size_stale_baseline: remove the entry", report
        )
        self.assertIn(
            "src/Deleted.ts: next_size_stale_baseline: remove the entry", report
        )
        self.assertEqual(
            updated,
            {
                "src/Legacy.svelte": 850,
                "src/Small.ts": 850,
                "src/Deleted.ts": 820,
            },
        )

    def test_tighten_lowers_ceilings_and_removes_entries_at_or_below_hard_limit(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            ceilings = self._setup_tree(
                root,
                {
                    "src/Legacy.svelte": 849,
                    "src/AtLimit.ts": 800,
                    "src/BelowLimit.ts": 750,
                    "src/Unchanged.ts": 900,
                },
                {
                    "src/Legacy.svelte": 850,
                    "src/AtLimit.ts": 860,
                    "src/BelowLimit.ts": 810,
                    "src/Deleted.ts": 830,
                    "src/Unchanged.ts": 900,
                },
            )
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(
                    ["--root", str(root), "--baseline", str(ceilings), "--tighten"]
                )
            self.assertEqual(code, 0)
            self.assertNotIn("next_size_stale_baseline", output.getvalue())
            raw = ceilings.read_bytes()
            self.assertNotIn(b"\r", raw)
            self.assertEqual(
                json.loads(raw.decode("utf-8")),
                {"src/Legacy.svelte": 849, "src/Unchanged.ts": 900},
            )

            # Tightened ceilings still enforce hard upper bounds.
            (root / "src/Legacy.svelte").write_bytes(b"// example\n" * 850)
            recheck = io.StringIO()
            with redirect_stdout(recheck):
                code = check_sizes(root, ceilings)
            self.assertEqual(code, 1)
            self.assertIn("src/Legacy.svelte: next_size_exceeded", recheck.getvalue())

    def test_tighten_refuses_to_rewrite_when_a_ceiling_is_exceeded(self) -> None:
        original = {"src/Shrunk.svelte": 900, "src/Grown.ts": 850}
        code, report, updated = self.report(
            {"src/Shrunk.svelte": 840, "src/Grown.ts": 851},
            original,
            tighten=True,
        )
        self.assertEqual(code, 1)
        self.assertIn("src/Grown.ts: next_size_exceeded", report)
        self.assertEqual(updated, original)

    def test_tighten_never_grandfathers_new_large_file(self) -> None:
        original = {"src/Legacy.svelte": 900}
        code, report, updated = self.report(
            {"src/Legacy.svelte": 850, "src/NewLarge.ts": 801},
            original,
            tighten=True,
        )
        self.assertEqual(code, 1)
        self.assertIn("src/NewLarge.ts: next_size_exceeded", report)
        self.assertEqual(updated, original)

    @unittest.skipIf(
        sys.platform == "win32" or getattr(os, "geteuid", lambda: 0)() == 0,
        "needs POSIX permissions as a non-root user",
    )
    def test_unreadable_subtree_fails_without_rewriting_baseline(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            original = {"src/locked/Grown.ts": 900}
            ceilings = self._setup_tree(
                root,
                {"src/App.svelte": 10, "src/locked/Grown.ts": 901},
                original,
            )
            locked = root / "src/locked"
            locked.chmod(0)
            try:
                err = io.StringIO()
                with redirect_stderr(err), redirect_stdout(io.StringIO()):
                    code = check_sizes(root, ceilings, tighten=True)
            finally:
                locked.chmod(0o755)
            self.assertEqual(code, 2)
            self.assertIn("next_size_unreadable_source", err.getvalue())
            self.assertEqual(json.loads(ceilings.read_text(encoding="utf-8")), original)

    def test_malformed_baseline_fails_with_code_2(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "src/App.svelte").write_bytes(b"// ok\n" * 10)
            ceilings = root / "baseline.json"
            ceilings.write_text('{"src/App.svelte": true}', encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                code = check_sizes(root, ceilings, tighten=True)
            self.assertEqual(code, 2)
            self.assertIn("next_size_invalid_baseline", err.getvalue())
