"""The public lookup boundary must not turn opaque loaded values back into Any."""

from pathlib import Path

import pytest

from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.server import queries

ROOT = Path(__file__).resolve().parents[1]


def test_929_lookup_documents_require_narrowing_and_preserve_typed_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mypy import api as mypy_api

    source = tmp_path / "lookup_contract.py"
    source.write_text(
        f"""
from typing_extensions import assert_type
from {queries.__name__} import QUERIES, query_variants
from wgsextract_cli.server.lookup_inputs import VariantInputs
from wgsextract_cli.server.path_guard import PathGuard
from wgsextract_cli.server.transport import VariantPage

guard = PathGuard([])
document = QUERIES["read_manifest"].run(guard, {{"path": "sample.manifest.json"}})
assert_type(document, dict[str, object])
assert_type(document["extension"], object)
page = query_variants(guard, VariantInputs(path="variants.tsv"))
assert_type(page, VariantPage)
""",
        encoding="utf-8",
    )
    fixtures_dir = ROOT / "out" / "test-fixtures"
    cache_dir = fixtures_dir / "mypy-query-documents"
    monkeypatch.chdir(ROOT)
    try:
        fixtures_dir.mkdir(parents=True, exist_ok=True)
        lock_path = fixtures_dir / "mypy-query-documents.lock"
    except OSError:
        cache_dir = tmp_path / "mypy-cache"
        lock_path = tmp_path / "mypy-cache.lock"
    with build_lock(str(lock_path)):
        stdout, stderr, exit_code = mypy_api.run(
            [
                "--config-file",
                str(ROOT / "pyproject.toml"),
                "--cache-dir",
                str(cache_dir),
                str(source),
            ]
        )
    assert exit_code == 0, stdout + stderr
