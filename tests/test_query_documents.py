"""The public lookup boundary must not turn opaque loaded values back into Any."""

import subprocess
import sys
from pathlib import Path

import pytest

from wgsextract_cli.core.file_lock import build_lock

ROOT = Path(__file__).resolve().parents[1]


def test_929_lookup_documents_require_narrowing_and_preserve_typed_pages(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.vep_pgs_helpers import shared_basetemp_cache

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
    cache_root = shared_basetemp_cache(tmp_path_factory, "mypy-query-documents")
    cache_root.mkdir(parents=True, exist_ok=True)
    cache_dir = cache_root / "cache"
    lock_path = cache_root / "cache.lock"
    monkeypatch.chdir(ROOT)
    with build_lock(str(lock_path)):
        # In-process, mypy keeps about 200 MB for the rest of the worker's run.
        checked = subprocess.run(
            [
                sys.executable,
                "-m",
                "mypy",
                "--config-file",
                str(ROOT / "pyproject.toml"),
                "--cache-dir",
                str(cache_dir),
                str(source),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    assert checked.returncode == 0, checked.stdout + checked.stderr
