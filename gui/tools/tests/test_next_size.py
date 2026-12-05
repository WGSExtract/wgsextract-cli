from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_next_size import check_sizes  # noqa: E402


class NextSizeTests(unittest.TestCase):
    def report(
        self, files: dict[str, int], baseline: dict[str, int]
    ) -> tuple[int, str]:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name, lines in files.items():
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"// example\r\n" * lines)
            ceilings = root / "baseline.json"
            ceilings.write_text(json.dumps(baseline), encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                status = check_sizes(root, ceilings)
            return status, output.getvalue()

    def test_large_sources_warn_but_generated_files_do_not_count(self) -> None:
        code, report = self.report({"src/View.svelte": 601, "dist/bundle.ts": 999}, {})
        self.assertEqual(code, 0)
        self.assertIn("src/View.svelte: next_size_warning", report)
        self.assertNotIn("dist/bundle.ts", report)

    def test_new_large_sources_and_legacy_growth_fail(self) -> None:
        code, report = self.report(
            {"src/New.ts": 801, "src/Legacy.svelte": 851}, {"src/Legacy.svelte": 850}
        )
        self.assertEqual(code, 1)
        self.assertIn("src/New.ts: next_size_exceeded", report)
        self.assertIn("src/Legacy.svelte: next_size_exceeded", report)

    def test_legacy_ceiling_must_shrink_with_the_file(self) -> None:
        code, report = self.report(
            {"src/Legacy.svelte": 849}, {"src/Legacy.svelte": 850}
        )
        self.assertEqual(code, 1)
        self.assertIn("next_size_stale_baseline: lower the ceiling to 849", report)
        code, _ = self.report({"src/Legacy.svelte": 849}, {"src/Legacy.svelte": 849})
        self.assertEqual(code, 0)
