"""#2836: microarray and lookup implementations retain task-owned imports."""

import ast
from collections.abc import Callable
from pathlib import Path
from typing import get_type_hints

import pytest

from wgsextract_cli.commands.lookup.gene import run_gene
from wgsextract_cli.commands.lookup.variant import run_lookup
from wgsextract_cli.commands.microarray.chm13 import run_chm13
from wgsextract_cli.commands.microarray.combined import _write_microarray_combined_kit
from wgsextract_cli.commands.microarray.compare import run_microarray_compare
from wgsextract_cli.commands.microarray.identify import run_chip
from wgsextract_cli.commands.microarray.liftover import run_microarray_liftover
from wgsextract_cli.commands.microarray.make import run_microarray
from wgsextract_cli.commands.microarray.merge import run_microarray_merge
from wgsextract_cli.commands.microarray.to_vcf import run_microarray_to_vcf
from wgsextract_cli.commands.microarray.vcf import _prepare_microarray_vcf

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "runner",
    [
        run_microarray,
        run_chm13,
        _write_microarray_combined_kit,
        _prepare_microarray_vcf,
        run_chip,
        run_microarray_compare,
        run_microarray_merge,
        run_microarray_liftover,
        run_microarray_to_vcf,
        run_lookup,
        run_gene,
    ],
)
def test_microarray_and_lookup_runner_annotations_resolve(
    runner: Callable[..., object],
) -> None:
    assert "params" in get_type_hints(runner)


def test_microarray_and_lookup_task_modules_use_absolute_imports() -> None:
    paths = list((ROOT / "src/wgsextract_cli/commands/microarray").glob("*.py"))
    paths += list((ROOT / "src/wgsextract_cli/commands/lookup").glob("*.py"))
    assert paths
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert not [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level
        ], path.relative_to(ROOT)
