"""#2836: GATK and FreeBayes runners retain task-owned runtime imports."""

import ast
from pathlib import Path
from typing import get_type_hints

import pytest

from wgsextract_cli.api._specs.call_variants import VcfFreebayesParams, VcfGatkParams
from wgsextract_cli.commands.call.freebayes import run_freebayes
from wgsextract_cli.commands.call.gatk import _gatk_gpu, run_gatk
from wgsextract_cli.commands.vcf.basic import CallerSetup

ROOT = Path(__file__).resolve().parents[1]


def test_gatk_and_freebayes_runner_annotations_resolve() -> None:
    assert get_type_hints(run_gatk)["params"] is VcfGatkParams
    assert get_type_hints(run_freebayes)["params"] is VcfFreebayesParams
    assert get_type_hints(_gatk_gpu)["setup"] == CallerSetup | None


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/commands/call/freebayes.py",
        "src/wgsextract_cli/commands/call/gatk.py",
        "src/wgsextract_cli/commands/call/gatk_scatter.py",
        "src/wgsextract_cli/commands/call/_gatk_gather.py",
    ],
)
def test_gatk_and_freebayes_task_modules_use_absolute_imports(path: str) -> None:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    assert not [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level
    ], path


def test_retired_gatk_and_freebayes_module_references_are_absent() -> None:
    retired = tuple(
        "wgsextract_cli.commands.vcf." + name
        for name in ("callers", "gatk_scatter", "_gatk_gather")
    )
    for name in (
        "src/wgsextract_cli/commands/call/small.py",
        "src/wgsextract_cli/server/preflight_resources.py",
    ):
        path = ROOT / name
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                names = [node.value]
            else:
                continue
            assert not any(
                name == old or name.startswith(old + ".")
                for name in names
                for old in retired
            ), path.relative_to(ROOT)
