"""The PR router rejects local artifacts and CI tests that miss their lane."""

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts.ci_repository_paths import (
    CI_TEST_REGISTRY,
    REGISTRY_MAX_BYTES,
    literal_ci_tests,
)
from scripts.ci_select_tests import CI_TESTS
from scripts.ci_test_dependencies import ROOT
from tests.ci_routing_helpers import run_router, stage_router
from tests.test_ci_changes import empty_routing_checkout as empty_routing_checkout


@pytest.mark.parametrize(
    ("path", "diagnostic"),
    [
        ("scratch_trial.py", "under scratch/"),
        ("capture.stdout", "under out/ or tmp/"),
        ("out/fixture.json", "untracked"),
        ("tests/test_ci_missing_policy.py", "register in CI_TESTS"),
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
    commit = [
        "git",
        "-c",
        "user.name=CI",
        "-c",
        "user.email=ci@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
    ]
    subprocess.run([*commit, "add fixture"], cwd=root, check=True)
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_router(root, "HEAD^")
    assert error.value.returncode == 1
    stderr = capfd.readouterr().err
    assert f"{path}:" in stderr
    assert diagnostic in stderr
    subprocess.run(["git", "rm", "--", path], cwd=root, check=True)
    subprocess.run([*commit, "remove fixture"], cwd=root, check=True)
    assert "routed=true" in run_router(root, "HEAD^").splitlines()


NEW_POLICY_TEST = "tests/test_ci_new_policy.py"
COMMIT = [
    "git",
    "-c",
    "user.name=CI",
    "-c",
    "user.email=ci@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "commit",
    "-qm",
]


def register_in_head(source: str) -> str:
    return source.replace(
        "CI_TESTS = (\n", f'CI_TESTS = (\n    "{NEW_POLICY_TEST}",\n', 1
    )


def compute_in_head(source: str) -> str:
    return source + f'\nCI_TESTS = (*CI_TESTS, "{NEW_POLICY_TEST}")\n'


def leave_unregistered(source: str) -> str:
    return source


def commit_new_ci_test(root: Path, edit_registry: Callable[[str], str]) -> None:
    """Commit main's registry, then a head that adds the CI test and edits it."""
    registry = root / CI_TEST_REGISTRY
    stage_router(root)
    subprocess.run(["git", "add", "--", CI_TEST_REGISTRY], cwd=root, check=True)
    subprocess.run([*COMMIT, "main registry"], cwd=root, check=True)
    registry.write_text(
        edit_registry(registry.read_text(encoding="utf-8")), encoding="utf-8"
    )
    (root / NEW_POLICY_TEST).parent.mkdir()
    (root / NEW_POLICY_TEST).write_text("\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "--", CI_TEST_REGISTRY, NEW_POLICY_TEST], cwd=root, check=True
    )
    subprocess.run([*COMMIT, "add CI test"], cwd=root, check=True)


def test_2384_main_ci_test_registry_stays_readable_as_data() -> None:
    source = (ROOT / CI_TEST_REGISTRY).read_bytes()
    assert literal_ci_tests(source) == CI_TESTS


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(b'CI_TESTS = "tests/test_ci_a.py"\n', id="bare-string"),
        pytest.param(b'CI_TESTS = {"tests/test_ci_a.py"}\n', id="set"),
        pytest.param(b'CI_TESTS = ("tests/test_ci_a.py", 1)\n', id="non-string"),
        pytest.param(b'CI_TESTS = ("a",)\nCI_TESTS = ("b",)\n', id="two-stores"),
        pytest.param(b'CI_TESTS: tuple[str, ...] = ("a",)\n', id="annotated"),
        pytest.param(b'CI_TESTS = ()\nCI_TESTS += ("a",)\n', id="augmented"),
        pytest.param(b'CI_TESTS, = (("a",),)\n', id="tuple-unpack"),
        pytest.param(
            b'CI_TESTS = ("a",)\n_d = {}\n_d[CI_TESTS] = ("b",)\n', id="subscript"
        ),
        pytest.param(b'A = "a"\nA = 1\nCI_TESTS = (A,)\n', id="rebound-int"),
        pytest.param(
            b'A = "a"\nimport os as A\nCI_TESTS = (A,)\n', id="rebound-import"
        ),
        pytest.param(b'A = "a"\ndef A(): pass\nCI_TESTS = (A,)\n', id="rebound-def"),
        pytest.param(
            b'A = "a"\nfor A in "b": pass\nCI_TESTS = (A,)\n', id="rebound-for"
        ),
        pytest.param(
            b'A = "a"\nwith open("f") as A: pass\nCI_TESTS = (A,)\n', id="rebound-with"
        ),
        pytest.param(b'CI_TESTS = ("\xff",)\n', id="non-utf8"),
        pytest.param(b"CI_TESTS = (\n", id="syntax-error"),
        pytest.param(b'CI_TESTS = ("a"' + b' + ""' * 1000 + b",)\n", id="deep-chain"),
        pytest.param(
            b'CI_TESTS = ("a",)\n#' + b"x" * REGISTRY_MAX_BYTES + b"\n", id="oversize"
        ),
    ],
)
def test_2384_head_registry_reader_fails_closed(source: bytes) -> None:
    assert literal_ci_tests(source) is None


def test_2384_ready_router_accepts_a_ci_test_registered_by_the_head(
    empty_routing_checkout: Path,
) -> None:
    commit_new_ci_test(empty_routing_checkout, register_in_head)
    # run_router restores main's router code; only the head's registry data differs.
    output = run_router(empty_routing_checkout, "HEAD^", "--ready")
    assert "routed=true" in output.splitlines()


@pytest.mark.parametrize("edit_registry", [leave_unregistered, compute_in_head])
def test_2384_ready_router_still_refuses_unregistered_or_computed_head_registry(
    empty_routing_checkout: Path,
    capfd: pytest.CaptureFixture[str],
    edit_registry: Callable[[str], str],
) -> None:
    commit_new_ci_test(empty_routing_checkout, edit_registry)
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_router(empty_routing_checkout, "HEAD^", "--ready")
    assert error.value.returncode == 1
    assert f"{NEW_POLICY_TEST}: register in CI_TESTS" in capfd.readouterr().err
