"""PEP 810 declarations for heavy imports used only when a command runs.

The locked Python predates PEP 810. Check its forward-compatible declaration
contract here; command tests cover the unchanged eager behavior.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("helper", "backend"),
    [
        ("src/wgsextract_cli/commands/alignment/short_reads.py", "psutil"),
        (
            "src/wgsextract_cli/commands/alignment/short_reads.py",
            "wgsextract_cli.core.bwa_mem2",
        ),
        (
            "src/wgsextract_cli/commands/alignment/short_reads.py",
            "wgsextract_cli.core.dense_suffix_array",
        ),
        (
            "src/wgsextract_cli/commands/alignment/preparation.py",
            "wgsextract_cli.core.bwa_mem2",
        ),
        (
            "src/wgsextract_cli/commands/alignment/preparation.py",
            "wgsextract_cli.core.dense_suffix_array",
        ),
        (
            "src/wgsextract_cli/commands/alignment/reads.py",
            "wgsextract_cli.core.ultima",
        ),
        (
            "src/wgsextract_cli/commands/alignment/read_groups.py",
            "wgsextract_cli.core.ultima",
        ),
        (
            "src/wgsextract_cli/commands/alignment/backends.py",
            "wgsextract_cli.core.ultima",
        ),
        ("src/wgsextract_cli/commands/reads/align.py", "psutil"),
        ("src/wgsextract_cli/commands/reads/align.py", "wgsextract_cli.core.bwa_mem2"),
        (
            "src/wgsextract_cli/commands/reads/align.py",
            "wgsextract_cli.core.dense_suffix_array",
        ),
        ("src/wgsextract_cli/commands/reads/align.py", "wgsextract_cli.core.ultima"),
        ("src/wgsextract_cli/commands/ancestry/admixture.py", "numpy"),
        ("src/wgsextract_cli/commands/ancestry/_ancestry_card.py", "numpy"),
        ("src/wgsextract_cli/commands/ancestry/_ancestry_microarray.py", "numpy"),
        ("src/wgsextract_cli/commands/ancestry/_cfasta.py", "numpy"),
        ("src/wgsextract_cli/commands/ancestry/_painting.py", "numpy"),
        ("src/wgsextract_cli/core/ancestry.py", "numpy"),
        ("src/wgsextract_cli/core/painting.py", "numpy"),
        ("src/wgsextract_cli/core/deepvariant_weights.py", "numpy"),
    ],
)
def test_heavy_import_has_pep810_declaration(helper: str, backend: str) -> None:
    tree = ast.parse((ROOT / helper).read_text(encoding="utf-8"))
    lazy_modules: set[str] = set()
    imports: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__lazy_modules__"
            for target in statement.targets
        ):
            lazy_modules = set(ast.literal_eval(statement.value))
        elif isinstance(statement, ast.Import):
            for alias in statement.names:
                if alias.name == backend:
                    assert backend in lazy_modules, (
                        f"{helper}: declare {backend} lazy before importing it"
                    )
                    imports.add(alias.name)
        elif isinstance(statement, ast.ImportFrom) and statement.module == backend:
            assert backend in lazy_modules
            imports.add(backend)
    # PEP 810 matches the import statement's module, not a from-list member.
    assert backend in imports, f"{helper}: use an explicit {backend} import"
