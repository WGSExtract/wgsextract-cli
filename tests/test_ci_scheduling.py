import io
import json
import os
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts.ci_impact_results import file_results
from scripts.ci_shard_receipt import combine
from scripts.ci_test_shards import (
    LANES,
    Shard,
    artifact_durations,
    plan,
    suite_files,
)
from scripts.ci_test_tiers import shared_fake_data
from tests import worker_resources
from wgsextract_cli.core.alignment.memory import WindowsCommitLimits

CI_POLICY = True

pytest_plugins = ["pytester"]

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("system_gib", [12, None], ids=["known-system", "job-only"])
def test_2952_windows_job_headroom_limits_automatic_workers(
    monkeypatch: pytest.MonkeyPatch,
    system_gib: int | None,
) -> None:
    gib = 1024**3
    monkeypatch.setattr(worker_resources, "available_memory", lambda: 10 * gib)
    monkeypatch.setattr(
        worker_resources,
        "windows_commit_limits",
        lambda: WindowsCommitLimits(
            system=system_gib * gib if system_gib is not None else None,
            job=3 * gib,
            process=gib,
        ),
    )
    available = worker_resources.available_test_memory()
    assert worker_resources.memory_worker_limit(available) == 2


@pytest.fixture
def pytester(pytester: pytest.Pytester) -> Iterator[pytest.Pytester]:
    pytester.makeini("[pytest]\naddopts = --disable-plugin-autoload")
    shared_fake_data.cache_clear()
    try:
        yield pytester
    finally:
        shared_fake_data.cache_clear()


@pytest.fixture(autouse=True)
def _repo_on_subprocess_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # The generated conftests import `tests.*`, which the pytester subprocess
    # can only resolve when the repository root is on its PYTHONPATH.
    existing = os.environ.get("PYTHONPATH")
    paths = [str(REPO_ROOT), *([existing] if existing else [])]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(paths))


def _clear_outer_xdist_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep an outer xdist worker's env vars from confusing an inner xdist run."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER_COUNT", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    monkeypatch.delenv("COMPUTE_LEASE_CORES", raising=False)


def test_shared_smoke_modules_run_on_one_xdist_worker(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_outer_xdist_env(monkeypatch)
    # #515: pytest 9.2 broke xdist's loadgroup, spreading these over workers.
    pytester.makeconftest("from tests.conftest import pytest_xdist_make_scheduler")
    # #1857: concurrent appends to one file can overwrite records on Windows.
    test = """
from pathlib import Path

def test_worker(request):
    worker = request.config.workerinput["workerid"]
    Path(__file__).with_suffix(".worker").write_text(worker, encoding="utf-8")
"""
    mark = "import pytest\npytestmark = pytest.mark.shared_fake_data\n"
    pytester.makeini(
        "[pytest]\naddopts = --disable-plugin-autoload\nmarkers = shared_fake_data"
    )
    pytester.makepyfile(
        test_first=mark + test, test_second=mark + test, test_other=test
    )
    # Without grouping, the first two modules should start on different workers.
    modules = ("test_first", "test_second", "test_other")
    (pytester.path / "out").mkdir()
    result = pytester.runpytest_inprocess(
        "-p",
        "xdist.plugin",
        "-n",
        "2",
        "--dist",
        "loadgroup",
        "-vv",
        "--basetemp",
        str(pytester.path / "out" / "pytest"),
        *(f"{module}.py" for module in modules),
    )

    result.assert_outcomes(passed=3)
    first, second, other = (
        (pytester.path / f"{module}.worker").read_text(encoding="utf-8")
        for module in modules
    )
    assert first == second != other


def test_1831_linux_arm64_powershell_tests_do_not_overlap(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_outer_xdist_env(monkeypatch)
    pytester.makeconftest("""
from unittest.mock import patch
from tests.conftest import pytest_xdist_make_scheduler as make_scheduler

def pytest_xdist_make_scheduler(config, log):
    with patch("sys.platform", "linux"), patch("platform.machine", return_value="aarch64"):
        return make_scheduler(config, log)
""")
    test = """
from pathlib import Path

def test_worker(request):
    worker = request.config.workerinput["workerid"]
    Path(__name__ + ".worker").write_text(worker)
"""
    pytester.makepyfile(
        test_windows_native_optional_deps=test,
        test_windows_source_archive=test,
        test_other=test,
    )
    (pytester.path / "out").mkdir()
    result = pytester.runpytest_inprocess(
        "-p",
        "xdist.plugin",
        "-n",
        "2",
        "--dist",
        "loadgroup",
        "--basetemp",
        str(pytester.path / "out" / "pytest"),
    )

    result.assert_outcomes(passed=3)
    worker = {
        path.stem: path.read_text(encoding="utf-8")
        for path in pytester.path.glob("*.worker")
    }
    assert (
        worker["test_windows_native_optional_deps"]
        == worker["test_windows_source_archive"]
        != worker["test_other"]
    )


def test_1218_user_config_and_home_do_not_leak_between_tests(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeconftest("from tests.conftest import _isolate_user_config")
    pytester.makepyfile(
        """
import os
from pathlib import Path
from wgsextract_cli.core import config

def test_first(tmp_path):
    own = tmp_path / "override.toml"
    own.write_text('reference_fasta = "/cfg/ref.fa"\\n')
    config.set_config_path(own)
    config.reload_settings()
    assert config.settings["reference_fasta"] == "/cfg/ref.fa"
    (Path(os.environ["HOME"]) / "left-behind").write_text("x")

def test_second():
    assert config.settings.get("reference_fasta") is None
    assert not (Path(os.environ["HOME"]) / "left-behind").exists()
"""
    )
    (pytester.path / "out").mkdir()
    result = pytester.runpytest_inprocess(
        "--basetemp", str(pytester.path / "out" / "pytest")
    )
    result.assert_outcomes(passed=2)


def test_1705_single_file_collection_does_not_read_unselected_tests(
    pytester: pytest.Pytester,
) -> None:
    # Check the unwanted file reads without a wall-clock assertion.
    pytester.makeconftest(
        f"""
import sys
from pathlib import Path

repo_tests = Path({str(REPO_ROOT / "tests")!r})

def audit(event, args):
    if event == "open" and isinstance(args[0], str):
        path = Path(args[0])
        if path.parent == repo_tests and path.match("test_*.py"):
            raise RuntimeError(f"Single-file collection read unrelated test {{path}}")

sys.addaudithook(audit)
from tests.conftest import pytest_addoption, pytest_collection_modifyitems
"""
    )
    pytester.makepyfile(test_only="def test_selected(): pass")
    result = pytester.runpytest_subprocess(
        "--collect-only",
        "-q",
        "--basetemp",
        str(pytester.path / "out" / "pytest"),
        "test_only.py",
    )
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["test_only.py::test_selected", "*1 test collected*"])


@pytest.mark.parametrize(
    ("tier", "passed", "deselected"),
    [
        ("all", 3, 0),
        ("core", 2, 1),
        ("integration", 1, 2),
    ],
)
def test_761_ci_tiers_preserve_every_test_including_new_modules(
    pytester: pytest.Pytester, tier: str, passed: int, deselected: int
) -> None:
    pytester.makeconftest(
        """
from tests.conftest import pytest_addoption, pytest_collection_modifyitems
"""
    )
    pytester.makepyfile(
        test_realign="def test_real_workflow(): pass",
        test_genotyping="def test_genotype(): pass",
        test_new_feature="def test_new_feature(): pass",
    )
    result = pytester.runpytest_inprocess(
        "--ci-tier",
        tier,
        "--basetemp",
        str(pytester.path / "out" / "pytest"),
    )
    result.assert_outcomes(passed=passed, deselected=deselected)


def test_1492_n_way_hash_fallback_runs_each_module_fixture_once(
    pytester: pytest.Pytester,
) -> None:
    pytester.makeconftest(
        """
from pathlib import Path
import pytest
from tests.conftest import pytest_addoption, pytest_collection_modifyitems

@pytest.fixture(scope="module", autouse=True)
def prepared_module(request):
    with Path("prepared.txt").open("a") as out:
        out.write(request.module.__name__ + "\\n")
"""
    )
    source = """
from pathlib import Path

def test_first():
    with Path("ran.txt").open("a") as out:
        out.write(__name__ + "::first\\n")

def test_second():
    with Path("ran.txt").open("a") as out:
        out.write(__name__ + "::second\\n")
"""
    names = ("test_new_feature", "test_sample", "test_other_feature", "test_another")
    pytester.makepyfile(**dict.fromkeys(names, source))
    for shard in ("0/3", "1/3", "2/3"):
        result = pytester.runpytest_inprocess(
            "--ci-tier",
            "core",
            "--ci-shard",
            shard,
            "--basetemp",
            str(pytester.path / "out" / shard.replace("/", "-")),
        )
        assert result.ret in {0, pytest.ExitCode.NO_TESTS_COLLECTED}
    assert sorted(
        (pytester.path / "prepared.txt").read_text(encoding="utf-8").splitlines()
    ) == sorted(names)
    assert sorted(
        (pytester.path / "ran.txt").read_text(encoding="utf-8").splitlines()
    ) == sorted(f"{name}::{case}" for name in names for case in ("first", "second"))


def test_1492_balance_three_jobs_without_splitting_shared_fixtures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    test_dir = Path("tests")
    test_dir.mkdir()
    files = [f"tests/test_shard_example_{i}.py" for i in range(25)]
    for path in files:
        Path(path).touch()
    for path in files[:2]:
        Path(path).write_text(
            "pytestmark = pytest.mark.shared_fake_data\n", encoding="utf-8"
        )
    durations = dict.fromkeys(files[:-1], 1200)
    durations.update({files[0]: 700, files[1]: 500})
    selection = json.dumps(files)
    shards = plan("ubuntu", selection, durations)
    contents = [set(json.loads(shard["selection"])) for shard in shards]
    assert len(shards) == 3
    assert len(set.union(*contents)) == sum(map(len, contents)) == len(files)
    assert any(set(files[:2]) <= group for group in contents)
    times = [shard["seconds"] for shard in shards]
    assert max(times) <= 1.2 * sum(times) / len(times)
    assert shards == plan("ubuntu", json.dumps(files[::-1]), durations)
    for timing in (durations, {}):
        assert len(plan("ubuntu", json.dumps(files[:2]), timing)) == 1
    one_file = json.dumps([files[0]])
    [small] = plan("ubuntu", one_file, durations, gate="symbol")
    assert json.loads(small["selection"]) == [files[0]]
    assert small["gate"] == "symbol"


@pytest.mark.parametrize(("seconds_per_module", "pr_job_count"), [(610, 1), (3000, 2)])
def test_1492_ubuntu_pr_budget_includes_selector_and_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seconds_per_module: int,
    pr_job_count: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("tests").mkdir()
    files = [f"tests/test_budget_{i}.py" for i in range(8)]
    for path in files:
        Path(path).touch()
    durations = dict.fromkeys(files, float(seconds_per_module))
    selection = json.dumps(files)

    assert len(plan("ubuntu", selection, durations)) == 2
    assert (
        len(
            plan(
                "ubuntu",
                selection,
                durations,
                pull_request=True,
            )
        )
        == pr_job_count
    )


def test_windows_duration_shards_preserve_selected_node_ids(
    pytester: pytest.Pytester,
) -> None:
    lane, seconds_per_module, count = "windows", 1000, 3
    files = []
    Path("tests").mkdir()
    for index in range(8):
        path = pytester.makepyfile(
            **{
                f"test_selected_{index}": "import pytest\n@pytest.mark.parametrize('value', [1, 2])\n"
                "def test_case(value): assert value > 0\n"
            }
        )
        target = Path("tests") / path.name
        path.rename(target)
        files.append(target.as_posix())
    pytester.makepyfile(test_unselected="def test_excluded(): pass")
    selection = json.dumps(files)
    durations = dict.fromkeys(files, float(seconds_per_module))
    shards = plan(lane, selection, durations, pull_request=True)
    assert len(shards) == count

    def collect(targets: list[str]) -> list[str]:
        result = pytester.runpytest_inprocess("--collect-only", "-q", *targets)
        assert result.ret == pytest.ExitCode.OK
        return [line for line in result.stdout.lines if "::test_case[" in line]

    before = collect(files)
    after = [
        node for shard in shards for node in collect(json.loads(shard["selection"]))
    ]
    assert len(before) == 16
    assert sorted(before) == sorted(after)
    assert len(after) == len(set(after))
    config = LANES[lane]
    job_seconds = [
        shard["seconds"] + (config.lead_setup if index == 0 else config.repeated_setup)
        for index, shard in enumerate(shards)
    ]
    # Whole files limit exact balance; the lead must get less pytest work.
    assert shards[0]["seconds"] < max(shard["seconds"] for shard in shards[1:])
    assert (
        max(job_seconds) - min(job_seconds)
        <= seconds_per_module / config.effective_workers
    )


def test_1492_partial_nightly_artifacts_do_not_seed_shard_estimates() -> None:
    def report(module: str, duration: float) -> bytes:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("shard-count", "2")
            archive.writestr(
                "pytest.xml",
                f'<testsuite><testcase classname="tests.{module}" name="test_case" '
                f'time="{duration}"/></testsuite>',
            )
        return stream.getvalue()

    evidence = {"all": report("test_first", 4), "shard-2": report("test_second", 9)}
    files = {"tests/test_first.py", "tests/test_second.py"}
    assert artifact_durations(evidence, files) == {
        "tests/test_first.py": 4,
        "tests/test_second.py": 9,
    }
    with pytest.raises(ValueError, match="incomplete timing run"):
        artifact_durations({"all": evidence["all"]}, files)


def test_1492_cross_module_xdist_group_stays_on_one_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("tests").mkdir()
    files = [f"tests/test_worker_{index}.py" for index in range(9)]
    for path in files:
        Path(path).touch()
    for path in files[:2]:
        Path(path).write_text(
            'import pytest\npytestmark = pytest.mark.xdist_group("fixture")\n',
            encoding="utf-8",
        )
    durations = dict.fromkeys(files, 350)
    durations.update({files[0]: 175, files[1]: 175})
    shards = plan("windows", json.dumps(files), durations)
    assert len(shards) == 2
    assert any(
        set(files[:2]) <= set(json.loads(shard["selection"])) for shard in shards
    )


def test_1492_bad_fixture_marker_does_not_hide_pytest_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("tests").mkdir()
    files = [f"tests/test_worker_{index}.py" for index in range(12)]
    for path in files:
        Path(path).touch()
    Path(files[0]).write_text("pytest.mark.xdist_group(", encoding="utf-8")
    shards = plan("macos", json.dumps(files), dict.fromkeys(files, 900))
    assert len(shards) == 2
    assert {path for shard in shards for path in json.loads(shard["selection"])} == set(
        files
    )


def test_1492_does_not_split_modules_already_running_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("tests").mkdir()
    files = ["tests/test_slow_a.py", "tests/test_slow_b.py"]
    for path in files:
        Path(path).touch()
    [shard] = plan(
        "ubuntu",
        json.dumps(files),
        dict(zip(files, [2500, 2300], strict=True)),
    )
    assert shard["seconds"] == 2500


def test_1492_imputation_shard_owns_tool_setup_and_suffix_tests_are_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("tests/nested").mkdir(parents=True)
    files = [
        "tests/test_imputation.py",
        "tests/nested/workflow_test.py",
        "tests/nested/test_helpers.py",
    ]
    for path in files:
        Path(path).touch()
    shards = plan("macos", "all", dict.fromkeys(files, 3000))
    assert set(suite_files()) == set(files)
    assert len(shards) == 1  # Two bins cannot meet the imbalance limit.
    for index in range(9):
        path = f"tests/test_more_{index}.py"
        Path(path).touch()
        files.append(path)
    shards = plan("macos", "all", dict.fromkeys(files, 900))
    assert len(shards) == 2
    assert "tests/test_imputation.py" in json.loads(shards[0]["selection"])
    assert {path for shard in shards for path in json.loads(shard["selection"])} == set(
        files
    )


def test_1492_sharded_linux_shadow_keeps_nonlead_failures(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    output = tmp_path / "shadow"
    for label, module, status in (
        ("all", "test_first", 0),
        ("shard-2", "test_second", 1),
    ):
        shard_dir = reports / f"tests-ubuntu-{label}"
        shard_dir.mkdir(parents=True)
        (shard_dir / "shard-exit-status").write_text(f"{status}\n", encoding="utf-8")
        failure = '<failure message="regression"/>' if status else ""
        (shard_dir / "pytest.xml").write_text(
            f'<testsuites><testsuite><testcase classname="tests.{module}" '
            f'name="test_case" time="1">{failure}</testcase></testsuite></testsuites>',
            encoding="utf-8",
        )
    shards: list[Shard] = [
        {
            "label": "all",
            "selection": '["tests/test_first.py"]',
            "gate": "universal-full",
            "seconds": 1,
        },
        {
            "label": "shard-2",
            "selection": '["tests/test_second.py"]',
            "gate": "universal-full",
            "seconds": 1,
        },
    ]
    combine(shards, reports, output)
    observed, unmapped = file_results(
        output / "pytest.xml", {"tests/test_first.py", "tests/test_second.py"}
    )
    assert unmapped == 0
    assert observed["tests/test_first.py"]["passed"] == 1
    assert observed["tests/test_second.py"]["failed"] == 1
    assert (output / "outcome").read_text(encoding="utf-8").strip() == "failure"
    decision = json.loads((output / "gate.json").read_text(encoding="utf-8"))
    assert decision == {
        "mode": "universal-full",
        "selection": ["tests/test_first.py", "tests/test_second.py"],
    }
    rerun = reports / "tests-ubuntu-shard-2"
    (rerun / "shard-exit-status").write_text("0\n", encoding="utf-8")
    (rerun / "pytest.xml").write_text(
        '<testsuite><testcase classname="tests.test_second" name="test_case" time="1"/></testsuite>',
        encoding="utf-8",
    )
    combine(shards, reports, output)
    observed, _ = file_results(output / "pytest.xml", set(observed))
    assert observed["tests/test_first.py"]["passed"] == 1
    assert observed["tests/test_second.py"]["passed"] == 1
    assert (output / "outcome").read_text(encoding="utf-8").strip() == "success"


@pytest.fixture(scope="module")
def _smoke_module():
    import tests.test_smoke_real_full as smoke

    return smoke


@pytest.mark.parametrize("required", [False, True])
def test_761_benchmark_smoke_cannot_silently_skip_missing_real_inputs(
    _smoke_module,
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    required: bool,
) -> None:
    import tests.real_smoke_data as real_smoke_data

    monkeypatch.setattr(_smoke_module, "REPO_ROOT", pytester.path, raising=False)
    monkeypatch.setattr(real_smoke_data, "REPO_ROOT", pytester.path)
    pytester.makeconftest(
        """
from pathlib import Path
from tests.conftest import pytest_addoption
import tests.test_smoke_real_full as smoke

# OS boundary: this isolated checkout has no benchmark or configured inputs.
smoke.REPO_ROOT = Path.cwd()
real_dataset = smoke.real_dataset
"""
    )
    pytester.makepyfile("def test_real_input(real_dataset): pass")
    flags = ["--ci-require-real-data"] if required else []
    result = pytester.runpytest_inprocess(
        *flags, "--basetemp", str(pytester.path / "out" / "pytest")
    )
    result.assert_outcomes(errors=int(required), skipped=int(not required))


@pytest.mark.parametrize(
    ("scenario", "expected_ret", "expected_entry"),
    [
        ("clean", pytest.ExitCode.OK, None),
        ("new_file", pytest.ExitCode.TESTS_FAILED, "leaked.json"),
        ("modified_file", pytest.ExitCode.TESTS_FAILED, "existing.json"),
        ("created_from_missing", pytest.ExitCode.TESTS_FAILED, "fresh.json"),
    ],
)
def test_2308_checkout_state_guard_catches_leaks_even_when_state_exists(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expected_ret: pytest.ExitCode,
    expected_entry: str | None,
) -> None:
    import tests.conftest as root_conftest

    state_dir = pytester.path / "state"
    existing = state_dir / "existing.json"
    if scenario != "created_from_missing":
        state_dir.mkdir()
        existing.write_text('{"ok": true}\n', encoding="utf-8")
        # Backdate so even a same-length overwrite changes mtime on coarse FSes.
        os.utime(existing, (1_700_000_000, 1_700_000_000))

    monkeypatch.setattr(root_conftest, "_CHECKOUT_STATE", state_dir)
    pytester.makeconftest(
        f"""
from pathlib import Path
import tests.conftest as root_conftest
from tests.conftest import pytest_sessionfinish, pytest_sessionstart

root_conftest._CHECKOUT_STATE = Path({str(state_dir)!r})
"""
    )
    bodies = {
        "clean": "def test_clean(): pass",
        "new_file": (
            f"from pathlib import Path\n"
            f"def test_leak():\n"
            f"    (Path({str(state_dir)!r}) / 'leaked.json').write_text('x', encoding='utf-8')\n"
        ),
        "modified_file": (
            f"from pathlib import Path\n"
            f"def test_modify():\n"
            f"    (Path({str(existing)!r})).write_text('{{\"ok\":false}}\\n', encoding='utf-8')\n"
        ),
        "created_from_missing": (
            f"from pathlib import Path\n"
            f"def test_create():\n"
            f"    d = Path({str(state_dir)!r})\n"
            f"    d.mkdir(parents=True, exist_ok=True)\n"
            f"    (d / 'fresh.json').write_text('x', encoding='utf-8')\n"
        ),
    }
    pytester.makepyfile(test_guard=bodies[scenario])
    (pytester.path / "out").mkdir()
    result = pytester.runpytest_inprocess(
        "--basetemp", str(pytester.path / "out" / "pytest")
    )
    assert result.ret == expected_ret
    stdout = result.stdout.str()
    if expected_entry is None:
        assert "point state_directory at tmp_path" not in stdout
    else:
        assert "point state_directory at tmp_path" in stdout
        assert expected_entry in stdout
    if scenario != "created_from_missing":
        assert existing.is_file()


@pytest.mark.parametrize("leaks", [False, True])
def test_2308_checkout_state_guard_works_under_xdist(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, leaks: bool
) -> None:
    import tests.conftest as root_conftest

    _clear_outer_xdist_env(monkeypatch)
    state_dir = pytester.path / "state"
    state_dir.mkdir()
    existing = state_dir / "existing.json"
    existing.write_text('{"ok": true}\n', encoding="utf-8")
    os.utime(existing, (1_700_000_000, 1_700_000_000))

    monkeypatch.setattr(root_conftest, "_CHECKOUT_STATE", state_dir)
    suite_dir = pytester.path / "test_suite"
    suite_dir.mkdir()
    (suite_dir / "conftest.py").write_text(
        f"""
from pathlib import Path
import tests.conftest as root_conftest
from tests.conftest import pytest_sessionfinish, pytest_sessionstart

root_conftest._CHECKOUT_STATE = Path({str(state_dir)!r})
""",
        encoding="utf-8",
    )
    (suite_dir / "test_clean.py").write_text(
        "def test_clean(request):\n    assert hasattr(request.config, 'workerinput')\n",
        encoding="utf-8",
    )
    if leaks:
        (suite_dir / "test_leak.py").write_text(
            f"""
from pathlib import Path

def test_leak(request):
    assert hasattr(request.config, "workerinput")
    target = Path({str(state_dir)!r}) / "nested" / "leaked.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("leak", encoding="utf-8")
""",
            encoding="utf-8",
        )
    else:
        (suite_dir / "test_other.py").write_text(
            "def test_other(request):\n    assert hasattr(request.config, 'workerinput')\n",
            encoding="utf-8",
        )

    (pytester.path / "out").mkdir()
    result = pytester.runpytest_inprocess(
        "-q",
        "-p",
        "xdist.plugin",
        "-n",
        "2",
        "--basetemp",
        str(pytester.path / "out" / "pytest"),
    )
    stdout = result.stdout.str()
    if leaks:
        assert result.ret == pytest.ExitCode.TESTS_FAILED
        assert stdout.count("point state_directory at tmp_path") == 1
        assert "nested/leaked.json" in stdout
    else:
        assert result.ret == pytest.ExitCode.OK
        assert "point state_directory at tmp_path" not in stdout
    assert existing.is_file()


def test_2308_state_snapshot_detects_size_mtime_and_directory_changes(
    tmp_path: Path,
) -> None:
    from tests.conftest import _snapshot_state, _state_changes

    state_dir = tmp_path / "state"
    missing_before = _snapshot_state(state_dir)
    assert missing_before == {}

    # Creating an empty state/ directory from missing is caught.
    state_dir.mkdir()
    assert _state_changes(missing_before, _snapshot_state(state_dir)) == ["."]

    # Unchanged pre-existing directory with files and broken symlink stays quiet.
    existing = state_dir / "existing.json"
    existing.write_text("abc", encoding="utf-8")
    os.utime(existing, (1_700_000_000, 1_700_000_000))
    if os.name == "posix":
        (state_dir / "dangling").symlink_to(tmp_path / "does-not-exist")
    before = _snapshot_state(state_dir)
    assert _state_changes(before, _snapshot_state(state_dir)) == []

    # Same mtime but different size is caught.
    existing.write_text("abcdef", encoding="utf-8")
    os.utime(existing, (1_700_000_000, 1_700_000_000))
    assert _state_changes(before, _snapshot_state(state_dir)) == ["existing.json"]

    # Adding an empty subdirectory is caught.
    before = _snapshot_state(state_dir)
    (state_dir / "card-locks").mkdir()
    assert _state_changes(before, _snapshot_state(state_dir)) == ["card-locks"]


def test_2786_state_snapshot_ignores_stale_listed_directory_metadata(
    tmp_path: Path,
) -> None:
    from tests.conftest import _snapshot_state, _state_changes

    # Windows lists a directory's metadata from its parent's index, which NTFS
    # refreshes only once something opens that directory, such as the snapshot
    # itself or a virus scanner. Backdating server/ and then adding jobs/ leaves
    # the listed mtime of server/ stale until the first snapshot opens it.
    server = tmp_path / "state" / "server"
    server.mkdir(parents=True)
    os.utime(server, (1_700_000_000, 1_700_000_000))
    (server / "jobs").mkdir()
    before = _snapshot_state(server.parent)
    assert _state_changes(before, _snapshot_state(server.parent)) == []


def test_ci8_checkout_state_guard_does_not_blame_tests_when_external_owner_holds_lock(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import sys

    import tests.conftest as root_conftest

    state_dir = pytester.path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    guard = jobs_dir / "owner.guard"
    guard.write_bytes(b"")

    # Spawn a separate OS process holding an exclusive lock on owner.guard
    # before pytest_sessionstart runs, simulating a live dev daemon.
    holder_code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "p = Path(sys.argv[1])\n"
        "f = p.open('r+b')\n"
        "if sys.platform == 'win32':\n"
        "    import msvcrt\n"
        "    msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)\n"
        "else:\n"
        "    import fcntl\n"
        "    fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
        "print('LOCKED', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(guard)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED"
        monkeypatch.setattr(root_conftest, "_CHECKOUT_STATE", state_dir)
        pytester.makeconftest(
            f"""
from pathlib import Path
import tests.conftest as root_conftest
from tests.conftest import pytest_sessionfinish, pytest_sessionstart

root_conftest._CHECKOUT_STATE = Path({str(state_dir)!r})
"""
        )
        # 1. Writes strictly inside the live-locked guard's subtree are tolerated.
        pytester.makepyfile(
            test_guard=(
                f"from pathlib import Path\n"
                f"def test_clean():\n"
                f"    (Path({str(jobs_dir)!r}) / 'heartbeat.json').write_text('{{}}', encoding='utf-8')\n"
            )
        )
        (pytester.path / "out").mkdir()
        result = pytester.runpytest_inprocess(
            "--basetemp", str(pytester.path / "out" / "pytest")
        )
        assert result.ret == pytest.ExitCode.OK
        stdout = result.stdout.str()
        assert "point state_directory at tmp_path" not in stdout
        assert "skipping checkout-state failure" in stdout

        # 2. Unrelated writes outside the locked guard's subtree STILL fail the run.
        card_locks = state_dir / "card-locks"
        sibling_dir = state_dir / "server" / "jobs-other"
        pytester.makepyfile(
            test_guard=(
                f"from pathlib import Path\n"
                f"def test_leaks_unrelated_state():\n"
                f"    (Path({str(jobs_dir)!r}) / 'heartbeat2.json').write_text('{{}}', encoding='utf-8')\n"
                f"    Path({str(card_locks)!r}).mkdir(parents=True, exist_ok=True)\n"
                f"    (Path({str(card_locks)!r}) / 'leaked.lock').write_text('x', encoding='utf-8')\n"
                f"    Path({str(sibling_dir)!r}).mkdir(parents=True, exist_ok=True)\n"
                f"    (Path({str(sibling_dir)!r}) / 'sibling.json').write_text('{{}}', encoding='utf-8')\n"
            )
        )
        leak_result = pytester.runpytest_inprocess(
            "--basetemp", str(pytester.path / "out" / "pytest-leak")
        )
        assert leak_result.ret == pytest.ExitCode.TESTS_FAILED
        leak_stdout = leak_result.stdout.str()
        failure_line = next(
            line
            for line in leak_stdout.splitlines()
            if "point state_directory at tmp_path" in line
        )
        assert "card-locks/leaked.lock" in failure_line
        assert "server/jobs-other/sibling.json" in failure_line
        assert "heartbeat2.json" not in failure_line
    finally:
        if holder.stdin is not None:
            holder.stdin.write("stop\n")
            holder.stdin.flush()
            holder.stdin.close()
        holder.wait(timeout=10)


def test_ci9_needs_tools_is_lazy_at_import_and_cached_per_session(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CI-9: ``needs_tools`` must not probe PATH/Pixi at import/collection time
    and must probe each tool at most once per pytest session during setup."""
    from tests.htslib_helpers import needs_tools
    from wgsextract_cli.core import dependencies

    probed: list[str] = []

    def fake_get_tool_path(tool: str) -> str | None:
        probed.append(tool)
        return "/fake/bin/present_tool" if tool == "present_tool" else None

    monkeypatch.setattr(dependencies, "get_tool_path", fake_get_tool_path)

    # Defining markers (module import time) must not invoke get_tool_path.
    mark_missing = needs_tools("missing_tool_ci9")
    mark_present = needs_tools("present_tool")
    assert mark_missing.name == "needs_tools"
    assert mark_present.name == "needs_tools"
    assert probed == []

    pytester.makeconftest(
        "from tests.conftest import pytest_addoption, pytest_runtest_setup\n"
    )
    pytester.makepyfile(
        test_lazy=(
            "from tests.htslib_helpers import needs_tools\n"
            "@needs_tools('missing_tool_ci9')\n"
            "def test_skipped_one():\n"
            "    assert False\n"
            "@needs_tools('missing_tool_ci9')\n"
            "def test_skipped_two():\n"
            "    assert False\n"
            "@needs_tools('present_tool')\n"
            "def test_runs_one():\n"
            "    assert True\n"
            "@needs_tools('present_tool')\n"
            "def test_runs_two():\n"
            "    assert True\n"
        )
    )
    (pytester.path / "out").mkdir()
    result = pytester.runpytest_inprocess(
        "-rs",
        "--basetemp",
        str(pytester.path / "out" / "pytest"),
    )
    result.assert_outcomes(passed=2, skipped=2)
    assert "missing_tool_ci9 missing" in result.stdout.str()
    # Each tool probed once across four test items.
    assert probed == ["missing_tool_ci9", "present_tool"]


@pytest.mark.parametrize(
    ("workers", "available", "expected"),
    [("auto", 4, 3), ("logical", 4, 3), ("5", 4, 5), ("1", 1, 1)],
)
def test_2977_worker_defaults_use_memory_but_explicit_counts_only_warn(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    workers: str,
    available: int,
    expected: int,
) -> None:
    _clear_outer_xdist_env(monkeypatch)
    pytester.makeconftest(
        "from tests.conftest import pytest_xdist_auto_num_workers, pytest_configure\n"
        "from tests import worker_resources\n"
        "import psutil\n"
        "psutil.cpu_count = lambda logical=True: 8\n"
        f"worker_resources.available_test_memory = lambda: {available} * 1024**3\n"
        "worker_resources.busy_cpus = lambda cpus: 0.0\n"
    )
    pytester.makepyfile(
        "def test_count(request):\n"
        f"    assert request.config.workerinput['workercount'] == {expected}\n"
    )
    result = pytester.runpytest_subprocess("-p", "xdist", "-n", workers, "-Werror")
    result.assert_outcomes(passed=1)
    if workers == "5":
        assert "5 explicit pytest workers need about 6.00 GiB" in result.stderr.str()
    elif workers == "1":
        assert "1 explicit pytest worker needs about 2.00 GiB" in result.stderr.str()
        assert "1.00 GiB is available" in result.stderr.str()


@pytest.mark.parametrize(
    ("environment", "workers", "expected"),
    [
        ({}, "auto", 3),
        ({}, "logical", 3),
        ({}, "5", 5),
        ({"PYTEST_XDIST_AUTO_NUM_WORKERS": "5"}, "auto", 5),
        ({"COMPUTE_LEASE_CORES": "4", "COMPUTE_LEASE_MEM": "16384"}, "auto", 4),
        ({"GITHUB_ACTIONS": "true"}, "auto", 8),
    ],
    ids=["auto", "logical", "explicit", "environment", "lease-only", "hosted"],
)
def test_3112_busy_cpus_limit_only_automatic_local_counts(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    environment: dict[str, str],
    workers: str,
    expected: int,
) -> None:
    _clear_outer_xdist_env(monkeypatch)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    pytester.makeconftest(
        "from tests.conftest import pytest_xdist_auto_num_workers, pytest_configure\n"
        "from tests import worker_resources\n"
        "import psutil\n"
        "psutil.cpu_count = lambda logical=True: 8\n"
        "psutil.getloadavg = lambda: (16.0, 16.0, 16.0)\n"
        "worker_resources.available_test_memory = lambda: 32 * 1024**3\n"
        "worker_resources.busy_cpus = lambda cpus: float(cpus)\n"
    )
    pytester.makepyfile(
        "def test_count(request):\n"
        f"    assert request.config.workerinput['workercount'] == {expected}\n"
    )
    result = pytester.runpytest_subprocess("-p", "xdist", "-n", workers)
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize("mode", ["auto", "logical"])
def test_2977_xdist_environment_count_is_explicit(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _clear_outer_xdist_env(monkeypatch)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    pytester.makeconftest(
        "from tests.conftest import pytest_xdist_auto_num_workers, pytest_configure\n"
        "from tests import worker_resources\n"
        "worker_resources.available_test_memory = lambda: 2 * 1024**3\n"
    )
    pytester.makepyfile(
        "def test_count(request):\n"
        "    assert request.config.workerinput['workercount'] == 2\n"
    )
    result = pytester.runpytest_subprocess("-p", "xdist", "-n", mode, "-Werror")
    result.assert_outcomes(passed=1)
    assert "2 explicit pytest workers need about 3.00 GiB" in result.stderr.str()
    assert result.stderr.str().count("pytest workers: 2") == 1


@pytest.mark.parametrize(
    ("leased_cores", "leased_mib", "expected"),
    [("4", "4096", 3), ("4", "2048", 1), ("4", "16384", 4), ("6", "2048", 4)],
    ids=["memory-bound", "one-worker", "roomy", "count-set-by-hand"],
)
def test_2977_a_lease_count_fits_the_memory_leased_with_it(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    leased_cores: str,
    leased_mib: str,
    expected: int,
) -> None:
    _clear_outer_xdist_env(monkeypatch)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "4")
    monkeypatch.setenv("COMPUTE_LEASE_CORES", leased_cores)
    monkeypatch.setenv("COMPUTE_LEASE_MEM", leased_mib)
    pytester.makeconftest(
        "from tests.conftest import pytest_xdist_auto_num_workers, pytest_configure\n"
        "from tests import worker_resources\n"
        "worker_resources.available_test_memory = lambda: 32 * 1024**3\n"
    )
    pytester.makepyfile(
        "def test_count(request):\n"
        f"    assert request.config.workerinput['workercount'] == {expected}\n"
    )
    result = pytester.runpytest_subprocess("-p", "xdist", "-n", "logical")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize("file_count", [2, 8, 24])
@pytest.mark.parametrize("seconds", [10, 600, 1800])
def test_windows_rebalance_never_adds_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_count: int, seconds: int
) -> None:
    from scripts import ci_test_shards

    monkeypatch.chdir(tmp_path)
    Path("tests").mkdir()
    paths = [f"tests/test_balance_{index}.py" for index in range(file_count)]
    for path in paths:
        Path(path).touch()
    durations = {path: float(seconds + index) for index, path in enumerate(paths)}
    selection = json.dumps(paths)
    after = plan("windows", selection, durations, pull_request=True)
    original_pack = ci_test_shards.pack
    monkeypatch.setattr(
        ci_test_shards,
        "pack",
        lambda groups, count, **kwargs: original_pack(groups, count),
    )
    before = plan("windows", selection, durations, pull_request=True)
    assert len(before) == len(after)


@pytest.mark.parametrize(
    ("workers", "warm", "directory", "expected"),
    [
        (0, False, True, False),
        (0, True, True, True),
        (0, True, False, False),
        (4, False, True, True),
    ],
)
def test_repository_scan_warmup_is_explicit_for_serial_collection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workers: int,
    warm: bool,
    directory: bool,
    expected: bool,
) -> None:
    from types import SimpleNamespace

    from tests import conftest

    target = tmp_path / "tests"
    target.mkdir()
    if not directory:
        target = target / "test_named.py"
        target.touch()
    options = {"numprocesses": workers, "warm_repo_scans": warm}
    config = SimpleNamespace(
        getoption=lambda name, default=None: options.get(name, default),
        args=[str(target)],
        invocation_params=SimpleNamespace(dir=tmp_path),
        stash={},
    )
    calls = []
    monkeypatch.setattr(
        conftest.subprocess,
        "Popen",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    conftest._start_repo_scan_warmup(config, tmp_path / "scans")
    assert len(calls) == int(expected)
    if expected:
        assert calls[0][0][0][1:3] == ["-m", "scripts.ci_scan_cache"]
        assert conftest._REPO_SCAN_WARMUP in config.stash


@pytest.mark.parametrize(
    ("exit_code", "status"),
    [
        (None, "stopped"),
        (0, "finished"),
        (1, "failed (exit 1)"),
        (-9, "failed (exit -9)"),
    ],
)
@pytest.mark.parametrize(
    "test_status", [pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED]
)
def test_scan_warmup_cleanup_does_not_replace_test_outcomes(
    exit_code: int | None,
    status: str,
    test_status: pytest.ExitCode,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace

    from tests import conftest

    calls = []
    process = SimpleNamespace(
        poll=lambda: exit_code,
        kill=lambda: calls.append("kill"),
        wait=lambda: calls.append("wait"),
    )
    session = SimpleNamespace(
        config=SimpleNamespace(stash={conftest._REPO_SCAN_WARMUP: process}),
        exitstatus=test_status,
    )
    conftest.pytest_sessionfinish(session)
    assert calls == (["kill", "wait"] if exit_code is None else [])
    assert session.exitstatus == test_status
    assert capsys.readouterr().out == f"\nRepository scan warmer: {status}\n"


def test_queue_collection_warms_scans_without_changing_worker_budget() -> None:
    import yaml

    job = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/pr_ci.yml").read_text(encoding="utf-8")
    )["jobs"]["queue-smoke"]
    collect = next(
        step
        for step in job["steps"]
        if step.get("name") == "Import the CLI and collect the tests on the merged tree"
    )["run"]
    assert '"--warm-repo-scans"' in collect
    assert '"--collect-only", "-n", "0"' in collect
    assert job["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "4"


def test_session_without_scan_warmer_prints_no_status(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace

    from tests import conftest

    session = SimpleNamespace(
        config=SimpleNamespace(stash={}), exitstatus=pytest.ExitCode.TESTS_FAILED
    )
    conftest.pytest_sessionfinish(session)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("status", ["finished", "failed (exit 1)", "stopped"])
@pytest.mark.parametrize("collection_exit", [0, 2])
@pytest.mark.parametrize("status_at_end", [False, True])
def test_queue_collection_echoes_warmer_status_without_changing_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    collection_exit: int,
    status_at_end: bool,
) -> None:
    import shutil
    import subprocess
    from typing import Any

    import yaml

    from wgsextract_cli.core import dependencies

    job = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/pr_ci.yml").read_text(encoding="utf-8")
    )["jobs"]["queue-smoke"]
    script = next(
        step
        for step in job["steps"]
        if step.get("name") == "Import the CLI and collect the tests on the merged tree"
    )["run"]
    source = script.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out").mkdir()
    monkeypatch.setattr(shutil, "which", lambda _: "wgsextract")
    monkeypatch.setattr(dependencies, "get_tool_path", lambda _: "fastvep")
    line = f"Repository scan warmer: {status}\n"
    detail = "collection detail\n" * 101

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        handle = kwargs.get("stdout")
        if handle is not None:
            assert "--collect-only" in command
            handle.write(detail + line if status_at_end else line + detail)
            return subprocess.CompletedProcess(command, collection_exit)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    if collection_exit:
        with pytest.raises(SystemExit) as raised:
            exec(compile(source, "queue-collection", "exec"), {})
        assert raised.value.code == collection_exit
    else:
        exec(compile(source, "queue-collection", "exec"), {})
    assert capsys.readouterr().out.splitlines().count(line.strip()) == 1
