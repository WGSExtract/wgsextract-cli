"""The public lookup boundary must not turn opaque loaded values back into Any."""

import os
import sys
from pathlib import Path

import pytest

from tests.bounded_child import run_child

ROOT = Path(__file__).resolve().parents[1]


def test_929_lookup_documents_require_narrowing_and_preserve_typed_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "lookup_contract.py"
    source.write_text(
        """
from typing_extensions import assert_type
from wgsextract_cli.server.queries import QUERIES, query_variants
from wgsextract_cli.server.lookup_inputs import VariantInputs
from wgsextract_cli.server.path_guard import PathGuard
from wgsextract_cli.server.transport import VariantPage

guard = PathGuard([])
document = QUERIES["read_manifest"].run(guard, {"path": "sample.manifest.json"})
assert_type(document, dict[str, object])
assert_type(document["extension"], object)
page = query_variants(guard, VariantInputs(path="variants.tsv"))
assert_type(page, VariantPage)
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(ROOT)
    # This one check has no later reader for the cache; keep mypy's heap out
    # of the worker, but don't serialize the imported type graph to disk.
    checked = run_child(
        [
            sys.executable,
            "-m",
            "mypy",
            "--config-file",
            str(ROOT / "pyproject.toml"),
            "--cache-dir",
            os.devnull,
            str(source),
        ]
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
