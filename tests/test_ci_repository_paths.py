"""The PR router rejects local artifacts and CI tests that miss their lane."""

import functools
import io
import os
import shutil
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from scripts import (
    ci_changes,
    ci_moves,
    ci_select_tests,
    ci_test_dependencies,
)
from scripts.ci_test_dependencies import marked_test_modules
from scripts.ci_test_markers import MARKER_MAX_BYTES, has_test_marker
from tests.ci_routing_helpers import stage_router
from wgsextract_cli.core.file_lock import build_lock

CI_POLICY = True

COMMIT = [
    "git",
    "-c",
    "user.name=CI",
    "-c",
    "user.email=ci@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
    "commit",
    "-qm",
]


def _shared_basetemp_cache(
    tmp_path_factory: pytest.TempPathFactory, namespace: str
) -> Path:
    basetemp = tmp_path_factory.getbasetemp()
    root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    return root / f".wgse-{namespace}-cache"


def _ensure_empty_checkout_template(cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    template_dir = cache_dir / "empty-routing-checkout"
    marker = template_dir / "complete"
    repo_dir = template_dir / "checkout"
    if marker.is_file() and repo_dir.is_dir():
        return repo_dir
    with build_lock(str(template_dir) + ".lock"):
        if marker.is_file() and repo_dir.is_dir():
            return repo_dir
        staging = cache_dir / f"empty-checkout-staging.{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        staged_repo = staging / "checkout"
        staged_repo.mkdir(parents=True)
        try:
            subprocess.run(["git", "init", "-q"], cwd=staged_repo, check=True)
            subprocess.run(
                ["git", "config", "maintenance.auto", "false"],
                cwd=staged_repo,
                check=True,
            )
            subprocess.run(
                ["git", "config", "gc.auto", "0"], cwd=staged_repo, check=True
            )
            subprocess.run(
                [*COMMIT, "base", "--allow-empty"], cwd=staged_repo, check=True
            )
            (staging / "complete").touch()
            if template_dir.exists():
                shutil.rmtree(template_dir)
            staging.rename(template_dir)
            return repo_dir
        finally:
            shutil.rmtree(staging, ignore_errors=True)


@pytest.fixture(scope="module")
def _empty_checkout_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _ensure_empty_checkout_template(
        _shared_basetemp_cache(tmp_path_factory, "ci-repo-paths")
    )


@pytest.fixture
def empty_routing_checkout(tmp_path: Path, _empty_checkout_template: Path) -> Path:
    root = tmp_path / "checkout"
    shutil.copytree(
        _empty_checkout_template, root, ignore=shutil.ignore_patterns("*.lock")
    )
    return root


def _run_router_in_process(root: Path, base: str, *args: str) -> str:
    """Execute ``scripts.ci_changes.main`` in-process against synthetic ``root``.

    Isolates all ``ROOT``-defaulted functions and per-root ``lru_cache`` tables so
    repeated calls on a mutating fixture checkout never read or pollute caches for
    the real repository root.
    """
    argv = [
        str(root / "scripts" / "ci_changes.py"),
        "--base",
        base,
        "--head",
        "HEAD",
        *args,
    ]
    stdout_buf = io.StringIO()

    def _fresh_cache(fn: Any) -> Any:
        return functools.lru_cache(maxsize=None)(fn.__wrapped__)

    fresh_marked = _fresh_cache(ci_test_dependencies.marked_test_modules)
    fresh_inputs = _fresh_cache(ci_test_dependencies.test_inputs)
    fresh_graph = _fresh_cache(ci_select_tests.import_graph)
    fresh_ctx = _fresh_cache(ci_select_tests.selection_context)
    fresh_globs = _fresh_cache(ci_select_tests._glob_inputs)
    fresh_docs = _fresh_cache(ci_test_dependencies.present_docs_test_targets)

    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(root)
        mp.setattr(sys, "argv", argv)
        # Scope all cached repository scanners to this call only.
        mp.setattr(ci_test_dependencies, "marked_test_modules", fresh_marked)
        mp.setattr(ci_select_tests, "marked_test_modules", fresh_marked)
        mp.setattr(ci_test_dependencies, "test_inputs", fresh_inputs)
        mp.setattr(ci_select_tests, "test_inputs", fresh_inputs)
        mp.setattr(ci_moves, "test_inputs", fresh_inputs)
        mp.setattr(ci_changes, "test_inputs", fresh_inputs)
        mp.setattr(ci_select_tests, "import_graph", fresh_graph)
        mp.setattr(ci_moves, "import_graph", fresh_graph)
        mp.setattr(ci_select_tests, "selection_context", fresh_ctx)
        mp.setattr(ci_moves, "selection_context", fresh_ctx)
        mp.setattr(ci_select_tests, "_glob_inputs", fresh_globs)
        mp.setattr(ci_test_dependencies, "present_docs_test_targets", fresh_docs)
        mp.setattr(ci_changes, "_TEST_INPUT_INDEX", {})
        # Rebind ROOT-defaulted repository arguments on ci_changes calls.
        for name in (
            "ci_path",
            "ci_policy_tests",
            "ci_test_targets",
            "docs_test_targets",
            "documentation_targets",
            "os_selection",
            "macos_test_required",
            "package_smoke_required",
            "queue_test_targets",
            "ready_optional_tests",
            "ready_test_selection",
            "repository_guard_targets",
            "routed_suites",
            "routes",
            "select_moves",
            "select_tests",
            "structural_test_targets",
        ):
            orig = getattr(ci_changes, name)
            mp.setattr(ci_changes, name, functools.partial(orig, repository=root))
        try:
            with redirect_stdout(stdout_buf):
                ci_changes.main()
        except SystemExit as exc:
            sys.stderr.flush()
            code = exc.code if isinstance(exc.code, int) else 1
            if code != 0:
                raise subprocess.CalledProcessError(code, argv) from None
    sys.stderr.flush()
    return stdout_buf.getvalue()


@pytest.mark.parametrize(
    ("path", "diagnostic"),
    [
        ("scratch_trial.py", "under scratch/"),
        ("capture.stdout", "under out/ or tmp/"),
        ("out/fixture.json", "untracked"),
        ("tests/test_ci_missing_policy.py", "declare CI_POLICY = True"),
    ],
)
def test_2068_pr_router_refuses_misplaced_new_files_but_allows_removal(
    empty_routing_checkout: Path,
    capfd: pytest.CaptureFixture[str],
    path: str,
    diagnostic: str,
) -> None:
    root = empty_routing_checkout
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", path], cwd=root, check=True)
    subprocess.run([*COMMIT, "add fixture"], cwd=root, check=True)
    with pytest.raises(subprocess.CalledProcessError) as error:
        _run_router_in_process(root, "HEAD^")
    assert error.value.returncode == 1
    stderr = capfd.readouterr().err
    assert f"{path}:" in stderr
    assert diagnostic in stderr
    subprocess.run(["git", "rm", "--", path], cwd=root, check=True)
    subprocess.run([*COMMIT, "remove fixture"], cwd=root, check=True)
    assert "routed=true" in _run_router_in_process(root, "HEAD^").splitlines()


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(b"CI_POLICY = False\n", id="false"),
        pytest.param(b"CI_POLICY = 1\n", id="integer"),
        pytest.param(b"CI_POLICY = bool(1)\n", id="computed"),
        pytest.param(b"if True:\n    CI_POLICY = True\n", id="nested"),
        pytest.param(b"CI_POLICY = True\nCI_POLICY = False\n", id="two-stores"),
        pytest.param(b"CI_POLICY = other = True\n", id="chained"),
        pytest.param(b"CI_POLICY: bool = True\n", id="annotated"),
        pytest.param(
            b"CI_POLICY = True\nimport os as CI_POLICY\n", id="rebound-import"
        ),
        pytest.param(
            b"CI_POLICY = True\nfor CI_POLICY in (): pass\n", id="rebound-for"
        ),
        pytest.param(
            b"CI_POLICY = True\n_d = {}\n_d[CI_POLICY] = False\n", id="subscript"
        ),
        pytest.param(b"CI_POLICY = True\n\xff", id="non-utf8"),
        pytest.param(b"CI_POLICY = True\n(", id="syntax-error"),
        pytest.param(b"CI_POLICY = True\n#" + b"x" * MARKER_MAX_BYTES, id="oversize"),
    ],
)
def test_has_test_marker_refuses_nonliteral_declarations(source: bytes) -> None:
    assert not has_test_marker(source, "CI_POLICY")


def test_marked_test_modules_keeps_routing_markers_independent(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    for name, source in {
        "test_first.py": "CI_POLICY = True\n",
        "test_second.py": "REPOSITORY_GUARD = True\n",
        "helper.py": "CI_POLICY = True\nREPOSITORY_GUARD = True\n",
    }.items():
        (tests / name).write_text(source, encoding="utf-8")
    assert marked_test_modules(tmp_path, "CI_POLICY") == {"tests/test_first.py"}
    assert marked_test_modules(tmp_path, "REPOSITORY_GUARD") == {"tests/test_second.py"}


@pytest.mark.parametrize("declaration", ["CI_POLICY = True", "CI_POLICY = bool(1)", ""])
def test_2384_ready_router_reads_marker_from_head_without_importing(
    empty_routing_checkout: Path,
    capfd: pytest.CaptureFixture[str],
    declaration: str,
) -> None:
    root = empty_routing_checkout
    path = "tests/test_ci_new_policy.py"
    target = root / path
    target.parent.mkdir()
    target.write_text(
        f'{declaration}\nraise RuntimeError("never import this")\n', encoding="utf-8"
    )
    subprocess.run(["git", "add", "--", path], cwd=root, check=True)
    subprocess.run([*COMMIT, "add new policy test"], cwd=root, check=True)
    target.unlink()  # The router may run from a checkout without the new test.
    if declaration == "CI_POLICY = True":
        assert (
            "routed=true"
            in _run_router_in_process(root, "HEAD^", "--ready").splitlines()
        )
    else:
        with pytest.raises(subprocess.CalledProcessError) as error:
            _run_router_in_process(root, "HEAD^", "--ready")
        assert error.value.returncode == 1
        assert f"{path}: declare CI_POLICY = True" in capfd.readouterr().err


def _run_staged_router_subprocess(root: Path, base: str, *args: str) -> str:
    """Run staged ``scripts/ci_changes.py`` in a real subprocess without parent PYTHONPATH."""
    script = stage_router(root)
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    return subprocess.check_output(
        [sys.executable, str(script), "--base", base, "--head", "HEAD", *args],
        cwd=root,
        env=env,
        text=True,
        encoding="utf-8",
    )


@pytest.mark.parametrize("mode", ["--ready", "--queue"])
def test_removed_policy_test_retains_its_routing_lane(
    empty_routing_checkout: Path, mode: str
) -> None:
    root = empty_routing_checkout
    path = "tests/test_ci_removed_policy.py"
    target = root / path
    target.parent.mkdir()
    for file in (target, target.with_name("test_ci_remaining.py")):
        file.write_text("CI_POLICY = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", "tests"], cwd=root, check=True)
    subprocess.run([*COMMIT, "add two policy tests"], cwd=root, check=True)
    subprocess.run(["git", "rm", "--", path], cwd=root, check=True)
    subprocess.run([*COMMIT, "remove one policy test"], cwd=root, check=True)
    # Keep one real staged subprocess invocation end-to-end; run the sibling in-process.
    runner = (
        _run_staged_router_subprocess if mode == "--ready" else _run_router_in_process
    )
    output = runner(root, "HEAD^", mode).splitlines()
    assert 'ci_tests=["tests/test_ci_remaining.py"]' in output
    assert "ci=true" in output
    assert "cli=false" in output
    assert "queue_runners=[]" in output
