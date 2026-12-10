"""The PR router rejects local artifacts and CI tests that miss their lane."""

import subprocess
from pathlib import Path

import pytest

from scripts.ci_test_dependencies import marked_test_modules
from scripts.ci_test_markers import MARKER_MAX_BYTES, has_test_marker
from tests.ci_routing_helpers import run_router
from tests.test_ci_changes import empty_routing_checkout as empty_routing_checkout

CI_POLICY = True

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
        run_router(root, "HEAD^")
    assert error.value.returncode == 1
    stderr = capfd.readouterr().err
    assert f"{path}:" in stderr
    assert diagnostic in stderr
    subprocess.run(["git", "rm", "--", path], cwd=root, check=True)
    subprocess.run([*COMMIT, "remove fixture"], cwd=root, check=True)
    assert "routed=true" in run_router(root, "HEAD^").splitlines()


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
        assert "routed=true" in run_router(root, "HEAD^", "--ready").splitlines()
    else:
        with pytest.raises(subprocess.CalledProcessError) as error:
            run_router(root, "HEAD^", "--ready")
        assert error.value.returncode == 1
        assert f"{path}: declare CI_POLICY = True" in capfd.readouterr().err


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
    output = run_router(root, "HEAD^", mode).splitlines()
    assert 'ci_tests=["tests/test_ci_remaining.py"]' in output
    assert "ci=true" in output
    assert "cli=false" in output
    assert "queue_runners=[]" in output
