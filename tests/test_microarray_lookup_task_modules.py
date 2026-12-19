"""#2836: microarray and lookup implementations retain task-owned imports."""

import ast
from collections.abc import Callable
from pathlib import Path
from typing import get_type_hints

import pytest

from wgsextract_cli import api
from wgsextract_cli.api._params import Params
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
    ("runner", "params"),
    [
        (run_microarray, api.MicroarrayMakeParams),
        (run_chm13, api.MicroarrayMakeParams),
        (_write_microarray_combined_kit, api.MicroarrayMakeParams),
        (_prepare_microarray_vcf, api.MicroarrayMakeParams),
        (run_chip, api.MicroarrayIdentifyParams),
        (run_microarray_compare, api.MicroarrayCompareParams),
        (run_microarray_merge, api.MicroarrayMergeParams),
        (run_microarray_liftover, api.MicroarrayLiftoverParams),
        (run_microarray_to_vcf, api.MicroarrayToVcfParams),
        (run_lookup, api.LookupVariantParams),
        (run_gene, api.LookupGeneParams),
    ],
)
def test_microarray_and_lookup_runner_annotations_resolve(
    runner: Callable[..., object], params: type[Params]
) -> None:
    assert get_type_hints(runner)["params"] is params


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
