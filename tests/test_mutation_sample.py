"""Regression tests for scripts/mutation_sample.py (#2297)."""

from __future__ import annotations

import os
import py_compile
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import mutation_sample
from scripts.mutation_sample import ModuleScore, Mutant, compare


def _score_entry(
    *,
    sha256: str,
    killed: int,
    total: int,
    sites_total: int = 30,
    site_prefix: str = "site",
) -> ModuleScore:
    mutants = [
        Mutant(f"{index}: {site_prefix}", index < killed, 0.1) for index in range(total)
    ]
    return ModuleScore(
        "src/example.py", sha256, ["tests/test_example.py"], sites_total, mutants
    )


def _baseline_entry(
    *, sha256: str, killed: int, total: int, site_prefix: str = "site"
) -> dict[str, dict[str, object]]:
    return {
        "src/example.py": {
            "module": "src/example.py",
            "sha256": sha256,
            "tests": ["tests/test_example.py"],
            "sites": 30,
            "mutants": [
                {
                    "site": f"{index}: {site_prefix}",
                    "killed": index < killed,
                    "seconds": 0.1,
                }
                for index in range(total)
            ],
            "killed": killed,
        }
    }


@pytest.mark.parametrize("use_pycache_prefix", [False, True])
def test_2454_same_size_mutant_is_not_masked_by_existing_pyc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_pycache_prefix: bool
) -> None:
    module = tmp_path / "sample_mod.py"
    source = "def is_one(x):\n    return x == 1\n"
    module.write_text(source, encoding="utf-8")
    (tmp_path / "test_sample_mod.py").write_text(
        "import sample_mod\n\ndef test_is_one():\n    assert sample_mod.is_one(1)\n",
        encoding="utf-8",
    )
    eq_site = next(
        index
        for index, label in enumerate(mutation_sample.mutation_sites(source))
        if "Eq -> NotEq" in label
    )
    assert len(mutation_sample.mutant(source, eq_site).encode()) == len(source.encode())

    # Pre-populate .pyc within the same timestamp second as the same-size mutant.
    if use_pycache_prefix:
        pyc_prefix = tmp_path / "pyc-prefix"
        subprocess.run(
            [
                sys.executable,
                "-c",
                f"import py_compile; py_compile.compile({str(module)!r}, doraise=True)",
            ],
            env={**os.environ, "PYTHONPYCACHEPREFIX": str(pyc_prefix)},
            check=True,
        )
        monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(pyc_prefix))
    else:
        monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
        py_compile.compile(str(module), doraise=True)
    monkeypatch.setattr(mutation_sample, "ROOT", tmp_path)

    result = mutation_sample.score(
        "sample_mod.py", ["test_sample_mod.py"], count=10, seed=1
    )

    eq_mutants = [item for item in result.mutants if "Eq -> NotEq" in item.site]
    assert len(eq_mutants) == 1
    assert eq_mutants[0].killed
    assert module.read_text(encoding="utf-8") == source


def test_2454_mutation_induced_collection_error_counts_as_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "init_mod.py"
    source = "READY = True\nif not READY:\n    raise RuntimeError('broken init')\n"
    module.write_text(source, encoding="utf-8")
    (tmp_path / "test_init_mod.py").write_text(
        "import init_mod\n\ndef test_ready():\n    assert init_mod.READY\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mutation_sample, "ROOT", tmp_path)

    result = mutation_sample.score(
        "init_mod.py", ["test_init_mod.py"], count=10, seed=1
    )

    assert len(result.mutants) == 2
    assert result.killed == 2
    assert module.read_text(encoding="utf-8") == source


def test_2454_mutation_induced_conftest_import_error_counts_as_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "cfg_mod.py"
    source = "OK = True\nif not OK:\n    raise RuntimeError('broken conftest dep')\n"
    module.write_text(source, encoding="utf-8")
    (tmp_path / "conftest.py").write_text("import cfg_mod\n", encoding="utf-8")
    (tmp_path / "test_cfg_mod.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    monkeypatch.setattr(mutation_sample, "ROOT", tmp_path)

    result = mutation_sample.score("cfg_mod.py", ["test_cfg_mod.py"], count=10, seed=1)

    assert len(result.mutants) == 2
    assert result.killed == 2


def test_2454_genuine_interruption_and_usage_errors_still_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "test_interrupt.py").write_text(
        "def test_ki():\n    raise KeyboardInterrupt()\n", encoding="utf-8"
    )
    monkeypatch.setattr(mutation_sample, "ROOT", tmp_path)

    with pytest.raises(SystemExit, match="pytest exited 2"):
        mutation_sample.run_tests(
            ["test_interrupt.py"], timeout=60, allow_collection_errors=True
        )

    with pytest.raises(SystemExit, match="pytest exited 4"):
        mutation_sample.run_tests(
            ["missing_test_file.py"], timeout=60, allow_collection_errors=True
        )


def test_2454_compare_uses_kill_rates_when_sample_settings_differ() -> None:
    baseline = _baseline_entry(sha256="abc", killed=8, total=10)

    # 12/30 (40%) must fail against an 8/10 (80%) baseline even with identical sha256.
    larger_worse = [_score_entry(sha256="abc", killed=12, total=30)]
    assert compare(larger_worse, baseline, seed=2297, baseline_seed=2297) == [
        "src/example.py: 12/30 < 8/10 (sample changed)"
    ]

    # Same kill rate (24/30 == 8/10) passes.
    larger_equal = [_score_entry(sha256="abc", killed=24, total=30)]
    assert compare(larger_equal, baseline, seed=2297, baseline_seed=2297) == []

    # Different seed with same sha256 and count reports sample changed, not identical sample.
    other_seed = [_score_entry(sha256="abc", killed=7, total=10)]
    assert compare(other_seed, baseline, seed=9999, baseline_seed=2297) == [
        "src/example.py: 7/10 < 8/10 (sample changed)"
    ]

    # Identical sample (same sha256, seed, sites) reports raw kill drop.
    same_sample_worse = [_score_entry(sha256="abc", killed=7, total=10)]
    assert compare(same_sample_worse, baseline, seed=2297, baseline_seed=2297) == [
        "src/example.py: 7 < 8"
    ]

    # Changed source reports source changed.
    changed_source = [_score_entry(sha256="def", killed=7, total=10)]
    assert compare(changed_source, baseline, seed=2297, baseline_seed=2297) == [
        "src/example.py: 7/10 < 8/10 (source changed)"
    ]


def test_2454_cli_rejects_non_positive_mutants() -> None:
    with pytest.raises(SystemExit) as exc_info:
        mutation_sample.main(["--mutants", "0"])
    assert exc_info.value.code == 2
