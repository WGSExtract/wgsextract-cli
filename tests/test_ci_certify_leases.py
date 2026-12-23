"""Certification workers under a resource lease (#2977)."""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import ci_certify
from scripts.ci_certify import run_layer

CI_POLICY = True


@pytest.fixture(autouse=True)
def _disable_child_pytest_plugin_autoload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")


@pytest.mark.parametrize(
    ("lease", "options", "workers", "expected"),
    [
        (("4", "2048"), [], None, ["-n", "logical", "--maxprocesses", "4"]),
        (("4", "2048"), [], 3, ["-n", "3"]),
        (("4", "2048"), ["-n", "2"], None, ["-n", "2"]),
        (
            ("4", "2048"),
            ["--maxprocesses=2"],
            None,
            ["-n", "logical", "--maxprocesses", "2"],
        ),
        (("6", "2048"), [], None, ["-n", "4"]),
        (("4", "unknown"), [], None, ["-n", "4"]),
    ],
    ids=["leased", "workers", "command", "maximum", "set-by-hand", "no-memory"],
)
def test_2977_a_leased_core_count_is_not_an_explicit_worker_count(
    lease: tuple[str, str],
    options: list[str],
    workers: int | None,
    expected: list[str],
) -> None:
    cores, memory = lease
    environment = {
        "PYTEST_XDIST_AUTO_NUM_WORKERS": "4",
        "COMPUTE_LEASE_CORES": cores,
        "COMPUTE_LEASE_MEM": memory,
    }
    assert (
        ci_certify.pytest_worker_options(["pytest", *options], workers, environment)
        == expected
    )


def _checkout_pytest_ini() -> str:
    """Import this checkout's tests and product: the certifier drops PYTHONPATH,
    and the environment may have another checkout installed."""
    root = Path(__file__).resolve().parents[1]
    paths = " ".join(shlex.quote(str(path)) for path in (root, root / "src"))
    return f"[pytest]\npythonpath = {paths}\n"


def test_2977_nested_certifier_runs_import_this_checkouts_product(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    product = Path(__file__).resolve().parents[1] / "src" / "wgsextract_cli"
    other = tmp_path / "other" / "wgsextract_cli"
    other.mkdir(parents=True)
    (other / "__init__.py").touch()
    Path("pytest.ini").write_text(_checkout_pytest_ini(), encoding="utf-8")
    Path("test_product.py").write_text(
        "from pathlib import Path\n"
        "import wgsextract_cli\n"
        "def test_product():\n"
        f"    assert Path(wgsextract_cli.__file__).parent == Path({str(product)!r})\n",
        encoding="utf-8",
    )
    # Stands in for an editable install of another checkout.
    code = (
        "import sys, pytest; "
        f"sys.path.insert(1, {str(other.parent)!r}); "
        "raise SystemExit(pytest.main(['-q', '-p', 'no:cacheprovider', 'test_product.py']))"
    )
    env = ci_certify.layer_command_env("generic", ["pytest"], clean_pytest_env=True)
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("inherited", ["", "-n 2", "-n0"])
def test_2977_leased_certification_runs_the_workers_that_fit_its_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: str
) -> None:
    monkeypatch.chdir(tmp_path)
    # Options from whoever runs this suite are explicit and would win (see below).
    monkeypatch.setenv("PYTEST_ADDOPTS", inherited)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "4")
    monkeypatch.setenv("COMPUTE_LEASE_CORES", "4")
    monkeypatch.setenv("COMPUTE_LEASE_MEM", "2048")
    Path("conftest.py").write_text(
        "from tests.conftest import pytest_configure, pytest_unconfigure, pytest_xdist_auto_num_workers\n",
        encoding="utf-8",
    )
    Path("test_count.py").write_text("def test_count(): pass\n", encoding="utf-8")
    Path("pytest.ini").write_text(_checkout_pytest_ini(), encoding="utf-8")
    command = [sys.executable, "-m", "pytest", "-p", "xdist", "-q", "test_count.py"]
    _, log = run_layer("generic", [command], "leased", None, clean_pytest_env=True)
    assert "pytest workers: 1 (automatic)" in Path(log).read_text(encoding="utf-8")
