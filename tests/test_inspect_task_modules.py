"""#2836: inspection and coverage retain task-owned runners and absolute imports."""

import ast
from pathlib import Path
from typing import get_type_hints

from wgsextract_cli import api
from wgsextract_cli.commands.inspect import run_inspect
from wgsextract_cli.commands.qc.coverage import run_coverage
from wgsextract_cli.commands.qc.targets import BedTarget

ROOT = Path(__file__).resolve().parents[1]


def test_inspect_and_coverage_runner_annotations_resolve() -> None:
    assert get_type_hints(run_inspect)["params"] is api.InspectParams
    assert get_type_hints(run_coverage)["params"] is api.QcCoverageParams
    assert get_type_hints(BedTarget.__init__)["histogram"] == dict[int, int]


def test_trio_sample_sex_uses_the_inspect_task_module() -> None:
    """#2836: function-local imports must follow the inspection module move too."""
    path = ROOT / "src/wgsextract_cli/commands/vcf/filter_trio.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and any(alias.name == "sample_sex" for alias in node.names)
    ]
    assert [(node.module, node.level) for node in imports] == [
        ("wgsextract_cli.commands.inspect.metrics", 0)
    ]


def test_inspect_and_coverage_task_modules_use_absolute_imports() -> None:
    paths = list((ROOT / "src/wgsextract_cli/commands/inspect").glob("*.py"))
    paths += [
        ROOT / "src/wgsextract_cli/commands/qc/coverage.py",
        ROOT / "src/wgsextract_cli/commands/qc/bins.py",
        ROOT / "src/wgsextract_cli/commands/qc/targets.py",
    ]
    assert paths
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert not [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level
        ], path.relative_to(ROOT)


def test_require_alignment_guides_hfasta_to_inspect(tmp_path):
    import pytest

    from wgsextract_cli.api import QcCoverageParams
    from wgsextract_cli.commands.inspect.runner import _require_alignment
    from wgsextract_cli.core.utils import UsageError

    path = tmp_path / "sample.hfna"
    path.write_text(">chr1\nACGT\n")
    with pytest.raises(UsageError, match="inspect"):
        _require_alignment(QcCoverageParams(input=path))
