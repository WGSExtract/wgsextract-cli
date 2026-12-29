"""Inspection leaf imports must not load unrelated format runners (#2606)."""

import os
import pickle
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib


@pytest.mark.parametrize("leaf", ["metrics", "cache", "vcf", "fastq"])
def test_inspect_leaf_does_not_load_dispatcher(leaf: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "if sys.argv[1] == 'metrics':\n"
            "    import wgsextract_cli.commands.inspect.metrics\n"
            "elif sys.argv[1] == 'cache':\n"
            "    import wgsextract_cli.commands.inspect.cache\n"
            "elif sys.argv[1] == 'vcf':\n"
            "    import wgsextract_cli.commands.inspect.vcf\n"
            "elif sys.argv[1] == 'fastq':\n"
            "    import wgsextract_cli.commands.inspect.fastq\n"
            "else:\n"
            "    raise AssertionError(sys.argv[1])\n"
            "assert 'wgsextract_cli.commands.inspect.dispatch' not in sys.modules\n"
            "assert 'wgsextract_cli.commands.inspect.runner' not in sys.modules\n",
            leaf,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@needs_htslib
def test_lineage_ancestry_runs_without_inspection_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean process catches even collection-time and function-local imports.

    These eleven small-input tests used to be selected for inspection-only edits
    through the package initializer, not because they use inspection formats.
    """
    script = """
import sys

class NoInspectFormats:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {
            'wgsextract_cli.commands.inspect.cfasta',
            'wgsextract_cli.commands.inspect.dispatch',
            'wgsextract_cli.commands.inspect.fastq',
            'wgsextract_cli.commands.inspect.runner',
            'wgsextract_cli.commands.inspect.vcf',
        }:
            raise AssertionError('unrelated inspection format imported: ' + fullname)
        return None

sys.meta_path.insert(0, NoInspectFormats())
import tests.test_raw_cfasta_lineage_ancestry
import pytest
raise SystemExit(pytest.main([
    '-q', '-p', 'no:cacheprovider', '--basetemp', sys.argv[1],
    'tests/test_raw_cfasta_lineage_ancestry.py',
]))
"""
    # Parent collection or xdist options must not bypass the child's blocker.
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    child_env = os.environ.copy()
    child_env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "child-pytest")],
        env=child_env,
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"\b11 passed\b", result.stdout), result.stdout
    assert "skipped" not in result.stdout, result.stdout


def test_inspect_compatibility_exports_resolve_to_original_objects() -> None:
    from wgsextract_cli.api._specs.inspect import InspectParams
    from wgsextract_cli.commands import inspect
    from wgsextract_cli.commands.inspect import dispatch, fastq, runner, vcf

    assert inspect.InspectParams is InspectParams
    assert inspect.run_inspect is dispatch.run_inspect
    assert inspect.cmd_inspect is dispatch.cmd_inspect
    assert (
        pickle.loads(b"cwgsextract_cli.commands.inspect\nrun_inspect\n.")
        is dispatch.run_inspect
    )
    assert (
        pickle.loads(b"cwgsextract_cli.commands.inspect\ncmd_inspect\n.")
        is dispatch.cmd_inspect
    )
    assert inspect.run_info is runner.run_info
    assert inspect.run_fastq_info is fastq.run_fastq_info
    assert inspect.run_vcf_info is vcf.run_vcf_info
    assert set(inspect.__all__) <= set(dir(inspect))
    unknown_name = "unknown_inspector"
    with pytest.raises(AttributeError, match="has no attribute 'unknown_inspector'"):
        getattr(inspect, unknown_name)
