"""The public lookup boundary must not turn opaque loaded values back into Any."""

import os
from pathlib import Path

from wgsextract_cli.server import queries

ROOT = Path(__file__).resolve().parents[1]


def test_929_lookup_documents_require_narrowing_and_preserve_typed_pages(
    tmp_path: Path,
) -> None:
    from mypy import api as mypy_api

    config = tmp_path / "mypy.ini"
    config.write_text(
        f"[mypy]\n"
        f"strict = True\n"
        f"ignore_missing_imports = True\n"
        f"mypy_path = {(ROOT / 'src').as_posix()}\n"
        f"[mypy-wgsextract_cli.core]\n"
        f"follow_imports = skip\n"
        f"[mypy-wgsextract_cli.core.*]\n"
        f"follow_imports = skip\n"
        f"[mypy-wgsextract_cli.api]\n"
        f"follow_imports = skip\n"
        f"[mypy-wgsextract_cli.api.*]\n"
        f"follow_imports = skip\n"
        f"[mypy-wgsextract_cli.commands]\n"
        f"follow_imports = skip\n"
        f"[mypy-wgsextract_cli.commands.*]\n"
        f"follow_imports = skip\n"
        f"[mypy-wgsextract_cli.policy]\n"
        f"follow_imports = skip\n"
        f"[mypy-wgsextract_cli.policy.*]\n"
        f"follow_imports = skip\n",
        encoding="utf-8",
    )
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
    stdout, stderr, exit_code = mypy_api.run(
        [
            "--config-file",
            str(config),
            "--cache-dir",
            os.devnull,
            "--no-incremental",
            "--follow-imports=silent",
            "--no-error-summary",
            "--no-pretty",
            str(source),
        ]
    )
    assert exit_code == 0, stdout + stderr
