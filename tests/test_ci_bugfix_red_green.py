"""Unit and fixture-repo tests for the bugfix red->green PR check (#2290)."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import ci_bugfix_gui
from scripts import ci_bugfix_red_green as bugfix_red_green_mod
from scripts.ci_bugfix_red_green import (
    DEFAULT_TIMEOUT_SECONDS,
    plan_changed_tests,
    run_pytest,
    touched_nodes_in_module,
    verify_red_green,
)
from scripts.ci_bugfix_red_green import (
    main as bugfix_main,
)
from scripts.ci_bugfix_verdict import ReplayRunResult
from scripts.ci_test_dependencies import ROOT
from tests.test_ci_required import LINUX_BASH, workflow_shell
from wgsextract_cli.core.file_lock import build_lock

CI_POLICY = True

REPO = "WGSExtract/wgsextract-cli"
GIT_COMMIT = (
    "git",
    "-c",
    "user.name=CI Test",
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
)


def test_2290_touched_nodes_in_module_targets_only_changed_tests() -> None:
    source = (
        "import pytest\n"
        "\n"
        "HELPER = 1\n"
        "\n"
        "def test_first():\n"
        "    assert True\n"
        "\n"
        "@pytest.mark.parametrize('x', [1, 2])\n"
        "def test_second(x):\n"
        "    assert x > 0\n"
        "\n"
        "class TestGroup:\n"
        "    VALUE = 1\n"
        "    def test_a(self):\n"
        "        assert True\n"
        "    def test_b(self):\n"
        "        assert True\n"
    )
    path = "tests/test_sample.py"
    assert touched_nodes_in_module(path, source, {6}) == [f"{path}::test_first"]
    assert touched_nodes_in_module(path, source, {8}) == [f"{path}::test_second"]
    assert touched_nodes_in_module(path, source, {15}) == [f"{path}::TestGroup::test_a"]
    assert touched_nodes_in_module(path, source, {13}) == [f"{path}::TestGroup"]
    assert touched_nodes_in_module(path, source, {3}) == [path]
    assert touched_nodes_in_module(path, source, None) == [path]
    assert touched_nodes_in_module(path, "def broken(:\n", {1}) == [path]


def test_2290_touched_nodes_in_module_selects_module_for_module_level_changes() -> None:
    source = (
        '"""Sample tests."""\n'
        "import pytest\n"
        "\n"
        "CASES = [1, 2]\n"
        "\n"
        "@pytest.fixture\n"
        "def value():\n"
        '    """Fixture value."""\n'
        "    # comment\n"
        "    return 1\n"
        "\n"
        "def test_first():\n"
        "    assert True\n"
        "\n"
        "@pytest.mark.parametrize('x', CASES)\n"
        "def test_cases(x):\n"
        "    assert x > 0\n"
    )
    path = "tests/test_sample.py"
    # Parameter list or fixture changed beside an unrelated test edit.
    assert touched_nodes_in_module(path, source, {4, 13}) == [path]
    assert touched_nodes_in_module(path, source, {10, 13}) == [path]
    # Imports, docstrings, comments and blank lines don't widen the selection.
    first = [f"{path}::test_first"]
    assert touched_nodes_in_module(path, source, {1, 2, 8, 9}) == []
    assert touched_nodes_in_module(path, source, {1, 2, 13}) == first
    assert touched_nodes_in_module(path, source, {8, 9, 11, 12, 13}) == first


@pytest.mark.skipif(sys.platform == "win32", reason="requires directory symlinks")
def test_2290_run_pytest_keeps_junit_ids_under_symlinked_root(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    alias = tmp_path / "alias"
    _write_files(tree, {"tests/test_sample.py": "def test_sample():\n    pass\n"})
    alias.symlink_to(tree, target_is_directory=True)

    result = run_pytest(
        alias,
        ["tests/test_sample.py"],
        junit_path=tmp_path / "result.xml",
        basetemp=tmp_path / "pytest-tmp",
        python_executable=sys.executable,
    )

    assert result.passed == {("tests.test_sample", "test_sample")}


@pytest.mark.parametrize("has_config", [False, True])
def test_2819_run_pytest_does_not_collect_shared_temp_ancestors(
    tmp_path: Path, has_config: bool
) -> None:
    tree = tmp_path / "tree"
    _write_files(
        tree,
        {
            "conftest.py": (
                "from pathlib import Path\n"
                "\n"
                "class CollectionBoundary:\n"
                "    def pytest_collect_directory(self, path, parent):\n"
                "        assert path.is_relative_to(Path(__file__).parent), "
                "f'collection escaped replay tree: {path}'\n"
                "\n"
                "def pytest_configure(config):\n"
                "    config.pluginmanager.register(CollectionBoundary())\n"
            ),
            "test_sample.py": (
                "def test_pass():\n"
                "    pass\n"
                "\n"
                "def test_fail():\n"
                "    assert False, 'expected regression failure'\n"
            ),
        },
    )
    if has_config:
        (tree / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    # Model unrelated workers' temporary directories next to the replay tree.
    (tmp_path / "bugfix-red-green-sibling").mkdir()

    result = run_pytest(
        tree,
        ["test_sample.py"],
        junit_path=tmp_path / "result.xml",
        basetemp=tmp_path / "pytest-tmp",
    )

    assert result.exit_code == 1, result.stdout + result.stderr
    assert result.collection_errors == ()
    assert result.passed == {("test_sample", "test_pass")}
    assert result.failed == {("test_sample", "test_fail")}


def test_2290_run_pytest_parallel_selection_and_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    tree = tmp_path / "tree"
    tree.mkdir()
    commands: list[list[str]] = []

    def fake_run(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    orig_import_module = importlib.import_module
    monkeypatch.setattr("scripts.ci_bugfix_red_green.subprocess.run", fake_run)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, package=None: (
            object()
            if name in {"xdist", "xdist.plugin", "xdist.newhooks", "execnet"}
            else orig_import_module(name, package)
        ),
    )

    def capture(
        targets: list[str],
        *,
        extra_args: tuple[str, ...] = (),
        python_executable: str = sys.executable,
        run_tree: Path = tree,
    ) -> list[str]:
        commands.clear()
        run_pytest(
            run_tree,
            targets,
            junit_path=tmp_path / "out.xml",
            basetemp=tmp_path / "bt",
            python_executable=python_executable,
            extra_args=extra_args,
        )
        return commands[-1]

    # Small batches (< 4 targets) stay serial with zero xdist overhead.
    for small_targets in (
        ["tests/test_a.py"],
        ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"],
        [f"tests/test_a.py::test_{i}" for i in range(4)],
        [
            "tests/test_a.py::test_1",
            "tests/test_a.py::test_2",
            "tests/test_b.py::test_1",
            "tests/test_c.py::test_1",
        ],
    ):
        cmd = capture(small_targets)
        assert "-n" not in cmd
        assert "--dist" not in cmd
        assert "xdist" not in cmd

    five_files = [f"tests/test_m{i}.py" for i in range(5)]

    # >= 4 distinct files enable bounded xdist loadgroup parallelism.
    parallel_cmd = capture(five_files)
    idx = parallel_cmd.index("xdist") - 1
    assert parallel_cmd[idx : idx + 7] == [
        "-p",
        "xdist",
        "-n",
        "4",
        "--dist",
        "loadgroup",
        "--max-worker-restart=0",
    ]

    # Worker count respects available CPUs and stays serial on 1-CPU hosts.
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    two_cpu_cmd = capture(five_files)
    assert two_cpu_cmd[two_cpu_cmd.index("-n") + 1] == "2"

    monkeypatch.setattr(os, "cpu_count", lambda: 1)
    assert "-n" not in capture(five_files)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)

    # Caller-supplied xdist or explicit config-file flags always take precedence.
    for override in (
        ("-n", "0"),
        ("-n2",),
        ("--numprocesses=2",),
        ("--dist=load",),
        ("-p", "no:xdist"),
        ("-c", "ci/pytest.ini"),
        ("--config-file=ci/pytest.ini",),
    ):
        override_cmd = capture(five_files, extra_args=override)
        assert override_cmd.count("--dist") <= 1
        assert "loadgroup" not in override_cmd

    # PYTEST_ADDOPTS (xdist or explicit -c/--config-file) and repo config addopts disable auto-xdist cleanly.
    for env_opt in ("-n0", "-c ci/pytest.ini", "--config-file=ci/pytest.ini"):
        monkeypatch.setenv("PYTEST_ADDOPTS", env_opt)
        env_cmd = capture(five_files)
        assert "-n" not in env_cmd
        assert "xdist" not in env_cmd
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)

    for cfg_name, cfg_body in (
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = "-p no:xdist"\n'),
        ("pytest.ini", "[pytest]\naddopts = -n 0\n"),
        ("tox.ini", "[pytest]\naddopts = -p no:xdist\n"),
        ("setup.cfg", "[tool:pytest]\naddopts = --numprocesses=0\n"),
    ):
        cfg_tree = tmp_path / f"cfg-{cfg_name.replace('.', '_')}"
        _write_files(cfg_tree, {cfg_name: cfg_body})
        cfg_cmd = capture(five_files, run_tree=cfg_tree)
        assert "-n" not in cfg_cmd
        assert "xdist" not in cfg_cmd

    # Missing or partially broken xdist (e.g. missing execnet) explicitly disables xdist autoload.
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, package=None: (
            (_ for _ in ()).throw(ModuleNotFoundError(name))
            if name == "execnet"
            else orig_import_module(name, package)
        ),
    )
    serial_cmd = capture(five_files)
    assert "-n" not in serial_cmd
    assert "--dist" not in serial_cmd
    assert "no:xdist" in serial_cmd
    assert "no:xdist.looponfail" in serial_cmd
    assert "xdist" not in serial_cmd

    # Confirmed xdist plugin startup failure (before JUnit XML) retries serially with -p no:xdist within remaining budget.
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, package=None: (
            object()
            if name in {"xdist", "xdist.plugin", "xdist.newhooks", "execnet"}
            else orig_import_module(name, package)
        ),
    )
    clock = [50.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    startup_calls: list[tuple[list[str], float]] = []
    startup_junit = tmp_path / "startup-retry.xml"

    def fake_startup_error(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        startup_calls.append((command, float(kwargs["timeout"])))  # type: ignore[arg-type]
        if len(startup_calls) == 1:
            clock[0] += 3.0
            return subprocess.CompletedProcess(
                command,
                4,
                "",
                'ERROR: Error importing plugin "xdist": broken plugin entry point\n',
            )
        startup_junit.write_text(
            '<testsuite><testcase classname="tests.test_m0" name="test_ok"/></testsuite>',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, ".", "")

    monkeypatch.setattr(
        "scripts.ci_bugfix_red_green.subprocess.run", fake_startup_error
    )
    recovered = run_pytest(
        tree,
        five_files,
        junit_path=startup_junit,
        basetemp=tmp_path / "bt-startup",
        timeout=10.0,
    )
    assert len(startup_calls) == 2
    assert "-n" in startup_calls[0][0]
    assert "-n" not in startup_calls[1][0]
    assert "no:xdist" in startup_calls[1][0]
    assert "no:xdist.looponfail" in startup_calls[1][0]
    assert [t for _, t in startup_calls] == [10.0, 7.0]
    assert recovered.exit_code == 0
    assert recovered.passed == {("tests.test_m0", "test_ok")}

    # Non-xdist startup failure (e.g. broken conftest.py) does NOT spuriously retry.
    conftest_calls: list[list[str]] = []

    def fake_conftest_error(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        conftest_calls.append(command)
        return subprocess.CompletedProcess(
            command,
            4,
            "",
            "ImportError while loading conftest '/tmp/tests/conftest.py'.\n",
        )

    monkeypatch.setattr(
        "scripts.ci_bugfix_red_green.subprocess.run", fake_conftest_error
    )
    conftest_res = run_pytest(
        tree,
        five_files,
        junit_path=tmp_path / "conftest-no-retry.xml",
        basetemp=tmp_path / "bt-conftest",
        timeout=10.0,
    )
    assert len(conftest_calls) == 1
    assert conftest_res.exit_code == 4

    # Non-default python_executable probes subprocess and falls back cleanly when missing.
    probe_rc = [1]

    def fake_probe_and_run(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if "-c" in command:
            return subprocess.CompletedProcess(command, probe_rc[0], "", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(
        "scripts.ci_bugfix_red_green.subprocess.run", fake_probe_and_run
    )
    missing_other = capture(five_files, python_executable="/fake/python-no-xdist")
    assert "-n" not in missing_other
    probe_rc[0] = 0
    present_other = capture(five_files, python_executable="/fake/python-with-xdist")
    assert present_other[present_other.index("-n") + 1] == "4"


_FIXTURE_REPO_TEMPLATE: tuple[Path, str] | None = None
_WARM_PYCACHE_LOCK = threading.Lock()
_WARM_PYCACHE_RESOLVED: dict[Path, Path | None] = {}
_ORIGINAL_SUBPROCESS_RUN = subprocess.run


def _remove_tree_if_present(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass


def _unique_resolved_prefixes() -> tuple[Path, ...]:
    candidates = [Path(sys.prefix).resolve()]
    base_prefix = Path(sys.base_prefix).resolve()
    if base_prefix not in candidates:
        candidates.append(base_prefix)
    # Drop any prefix nested inside an already-selected prefix so symlinks never overlap.
    selected: list[Path] = []
    for candidate in sorted(candidates, key=lambda p: len(p.parts)):
        if not any(candidate.is_relative_to(parent) for parent in selected):
            selected.append(candidate)
    return tuple(selected)


def _ensure_warm_pycache(cache_dir: Path) -> Path | None:
    """Pre-compile stdlib/pytest/plugin bytecode once per pytest run (POSIX).

    Each child ``run_pytest`` still receives its own fresh ``PYTHONPYCACHEPREFIX``
    so fixture-repo sources under ``tmp_path`` are always compiled from scratch
    and never touch ``tree/__pycache__``; only immutable ``sys.prefix`` bytecode
    is symlinked into the per-run prefix directory.
    """
    if sys.platform == "win32":
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    warm_dir = cache_dir / "warm-pycache"
    ready = warm_dir / ".ready"
    if ready.is_file():
        return warm_dir
    with build_lock(str(warm_dir) + ".lock"):
        if ready.is_file():
            return warm_dir
        staging = cache_dir / f"warm-pycache-staging.{os.getpid()}"
        work = cache_dir / f"warm-pycache-work.{os.getpid()}"
        _remove_tree_if_present(staging)
        _remove_tree_if_present(work)
        staging.mkdir(parents=True)
        work.mkdir(parents=True)
        try:
            dummy_files = []
            for idx in range(4):
                dummy = work / f"test_warm_{idx}.py"
                dummy.write_text(
                    f"def test_warm_{idx}():\n    assert True\n", encoding="utf-8"
                )
                dummy_files.append(str(dummy))
            base_env = {
                k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")
            }
            base_env["PYTHONPYCACHEPREFIX"] = str(staging)
            # Warm stdlib + pytest + autoloaded plugins (and xdist when available)
            # once per pytest run so tests that clear PYTEST_DISABLE_PLUGIN_AUTOLOAD
            # also hit precompiled bytecode; fall back cleanly on any failure.
            warm_cmd = [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--no-header",
                "-p",
                "no:cacheprovider",
                f"--rootdir={work}",
                f"--confcutdir={work}",
            ]
            if bugfix_red_green_mod._python_has_xdist(sys.executable):
                warm_cmd.extend(["-n", "1", "--dist", "loadgroup", dummy_files[0]])
            else:
                warm_cmd.append(dummy_files[0])
            try:
                completed = _ORIGINAL_SUBPROCESS_RUN(
                    warm_cmd,
                    cwd=work,
                    env=base_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                return None
            if completed.returncode != 0 or not any(staging.rglob("*.pyc")):
                return None
            _remove_tree_if_present(warm_dir)
            staging.rename(warm_dir)
            tmp_ready = warm_dir / f".ready.{os.getpid()}.tmp"
            tmp_ready.write_text("ok\n", encoding="utf-8")
            tmp_ready.replace(ready)
            return warm_dir
        finally:
            _remove_tree_if_present(staging)
            _remove_tree_if_present(work)


def _seed_pycache_prefixes(
    pycache_dir: Path, tree: Path, warm_dir: Path, prefixes: tuple[Path, ...]
) -> None:
    resolved_tree = tree.resolve()
    for prefix in prefixes:
        if resolved_tree.is_relative_to(prefix) or prefix.is_relative_to(resolved_tree):
            continue
        prefix_rel = prefix.relative_to(prefix.anchor)
        warm_prefix = warm_dir / prefix_rel
        if not warm_prefix.is_dir():
            continue
        target = pycache_dir / prefix_rel
        if target.exists() or target.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.symlink_to(warm_prefix, target_is_directory=True)
        except FileExistsError:
            pass


def _ensure_shared_fixture_template(cache_dir: Path) -> tuple[Path, str]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    template_dir = cache_dir / "fixture-repo-template"
    ready = template_dir / ".ready"
    sha_file = template_dir / "base_sha.txt"
    repo_dir = template_dir / "fixture-repo"
    if ready.is_file() and sha_file.is_file() and repo_dir.is_dir():
        return repo_dir, sha_file.read_text(encoding="utf-8").strip()
    with build_lock(str(template_dir) + ".lock"):
        if ready.is_file() and sha_file.is_file() and repo_dir.is_dir():
            return repo_dir, sha_file.read_text(encoding="utf-8").strip()
        staging = cache_dir / f"fixture-repo-staging.{os.getpid()}"
        _remove_tree_if_present(staging)
        template = staging / "fixture-repo"
        template.mkdir(parents=True)
        try:
            subprocess.run(["git", "init", "-q"], cwd=template, check=True)
            # Disable background auto-maintenance so detached git processes never
            # create/unlink transient .git/objects/maintenance.lock during copytree.
            subprocess.run(
                ["git", "config", "maintenance.auto", "false"],
                cwd=template,
                check=True,
            )
            subprocess.run(["git", "config", "gc.auto", "0"], cwd=template, check=True)
            _write_files(
                template,
                {
                    "src/demo/__init__.py": "",
                    "src/demo/calc.py": (
                        "def add(a: int, b: int) -> int:\n"
                        "    return a - b  # intentional bug on merge-base\n"
                    ),
                    "tests/test_calc.py": (
                        "from demo.calc import add\n"
                        "\n"
                        "def test_zero_identity():\n"
                        "    assert add(5, 0) == 5\n"
                    ),
                },
            )
            base_sha = _commit(template, "base with bug")
            (staging / "base_sha.txt").write_text(base_sha + "\n", encoding="utf-8")
            _remove_tree_if_present(template_dir)
            staging.rename(template_dir)
            tmp_ready = template_dir / f".ready.{os.getpid()}.tmp"
            tmp_ready.write_text("ok\n", encoding="utf-8")
            tmp_ready.replace(ready)
            return repo_dir, base_sha
        finally:
            _remove_tree_if_present(staging)


@pytest.fixture(scope="module")
def _shared_bugfix_cache(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, tuple[Path, ...], Path]:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    global _FIXTURE_REPO_TEMPLATE
    cache_dir = shared_basetemp_cache(tmp_path_factory, "bugfix-red-green")
    _FIXTURE_REPO_TEMPLATE = _ensure_shared_fixture_template(cache_dir)
    node_cache_dir = cache_dir / "node-compile-cache"
    node_cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir, _unique_resolved_prefixes(), node_cache_dir


def _get_warm_pycache(cache_dir: Path) -> Path | None:
    if cache_dir in _WARM_PYCACHE_RESOLVED:
        return _WARM_PYCACHE_RESOLVED[cache_dir]
    with _WARM_PYCACHE_LOCK:
        if cache_dir not in _WARM_PYCACHE_RESOLVED:
            _WARM_PYCACHE_RESOLVED[cache_dir] = _ensure_warm_pycache(cache_dir)
        return _WARM_PYCACHE_RESOLVED[cache_dir]


@pytest.fixture(autouse=True)
def _fast_child_pytest(
    monkeypatch: pytest.MonkeyPatch,
    _shared_bugfix_cache: tuple[Path, tuple[Path, ...], Path],
) -> None:
    # Child pytest runs execute tiny synthetic demo repos that only need built-in plugins.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    cache_dir, prefixes, node_cache_dir = _shared_bugfix_cache
    monkeypatch.setenv("NODE_COMPILE_CACHE", str(node_cache_dir))
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_audit", "false")
    monkeypatch.setenv("npm_config_fund", "false")
    monkeypatch.setenv("npm_config_update_notifier", "false")
    monkeypatch.setenv("npm_config_progress", "false")
    if sys.platform == "win32":
        return
    real_exec_pytest = bugfix_red_green_mod._exec_pytest

    def _seeded_exec_pytest(
        command: list[str] | tuple[str, ...],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout: float,
    ) -> tuple[int, bool, str, str]:
        pycache = env.get("PYTHONPYCACHEPREFIX")
        if (
            pycache
            and len(command) >= 3
            and command[0] == sys.executable
            and list(command[1:3]) == ["-m", "pytest"]
            and Path(pycache).is_dir()
        ):
            warm_dir = _get_warm_pycache(cache_dir)
            if warm_dir is not None:
                _seed_pycache_prefixes(Path(pycache), cwd, warm_dir, prefixes)
        return real_exec_pytest(command, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(bugfix_red_green_mod, "_exec_pytest", _seeded_exec_pytest)


def _make_fixture_repo(tmp_path: Path) -> tuple[Path, str]:
    global _FIXTURE_REPO_TEMPLATE
    if _FIXTURE_REPO_TEMPLATE is None or not _FIXTURE_REPO_TEMPLATE[0].is_dir():
        template_root = Path(tempfile.mkdtemp(prefix="bugfix-fixture-template-"))
        atexit.register(shutil.rmtree, template_root, ignore_errors=True)
        template = template_root / "fixture-repo"
        template.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=template, check=True)
        # Disable background auto-maintenance so detached git processes never
        # create/unlink transient .git/objects/maintenance.lock during copytree.
        subprocess.run(
            ["git", "config", "maintenance.auto", "false"], cwd=template, check=True
        )
        subprocess.run(["git", "config", "gc.auto", "0"], cwd=template, check=True)
        _write_files(
            template,
            {
                "src/demo/__init__.py": "",
                "src/demo/calc.py": (
                    "def add(a: int, b: int) -> int:\n"
                    "    return a - b  # intentional bug on merge-base\n"
                ),
                "tests/test_calc.py": (
                    "from demo.calc import add\n"
                    "\n"
                    "def test_zero_identity():\n"
                    "    assert add(5, 0) == 5\n"
                ),
            },
        )
        base_sha = _commit(template, "base with bug")
        _FIXTURE_REPO_TEMPLATE = (template, base_sha)
    template, base = _FIXTURE_REPO_TEMPLATE
    repo = tmp_path / "fixture-repo"
    shutil.copytree(template, repo, ignore=shutil.ignore_patterns("*.lock"))
    return repo, base


def _write_files(repo: Path, files: dict[str, str | None]) -> None:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run([*GIT_COMMIT, message], cwd=repo, check=True)
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True, encoding="utf-8"
    ).strip()


def _worktree_count(repo: Path) -> int:
    out = subprocess.check_output(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        text=True,
        encoding="utf-8",
    )
    return sum(1 for line in out.splitlines() if line.startswith("worktree "))


@pytest.mark.parametrize(
    ("before", "after", "expected_suffixes"),
    [
        pytest.param(
            "import pytest\n\ndef test_example():\n    pass\n\n\n"
            "@pytest.fixture(autouse=True)\ndef setup():\n    pass\n",
            "import pytest\n\ndef test_example():\n    pass\n\n",
            ("",),
            id="trailing-autouse-fixture",
        ),
        pytest.param(
            "def test_example():\n    pass\n# trailing comment\n",
            "def test_example():\n    pass\n",
            (),
            id="trailing-comment",
        ),
        pytest.param(
            "import contextlib\ndef test_example():\n    pass\n",
            "def test_example():\n    pass\n",
            (),
            id="import",
        ),
        pytest.param(
            'def test_example():\n    """Test description."""\n    pass\n',
            "def test_example():\n    pass\n",
            (),
            id="docstring",
        ),
        pytest.param(
            "def test_example():\n    pass\n    assert True\n",
            "def test_example():\n    pass\n",
            ("::test_example",),
            id="test-body-statement",
        ),
        pytest.param(
            "def test_example():\n    pass\ndef test_removed():\n    pass\n",
            "def test_example():\n    pass\n",
            (),
            id="removed-test",
        ),
    ],
)
def test_2290_plan_changed_tests_maps_deleted_lines_to_surviving_targets(
    tmp_path: Path, before: str, after: str, expected_suffixes: tuple[str, ...]
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    path = "tests/test_calc.py"
    _write_files(repo, {path: before})
    parent = _commit(repo, "add test source before deletion")
    _write_files(repo, {path: after})
    head = _commit(repo, "delete lines from test source")

    _, targets, _ = plan_changed_tests(repo, parent, head, repo, [])

    assert targets == [path + suffix for suffix in expected_suffixes]


def test_2607_preflight_selects_only_changed_new_ui_test_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    # Sandbox paths, not inputs in the checkout used by test selection.
    gui = "/".join(("gui", "next"))
    tests = f"{gui}/tests/"
    _write_files(repo, {tests + "removed.test.ts": "", tests + "unchanged.test.ts": ""})
    parent = _commit(repo, "existing GUI tests")
    _write_files(
        repo,
        {
            tests + "added.test.mjs": "// new JavaScript test\n",
            tests + "added.test.ts": "// new unit test\n",
            tests + "new.browser.mjs": "// new browser test\n",
            tests + "removed.test.ts": None,
            tests + "browser.mjs": "// fixture helper\n",
            tests + "nested/unregistered.test.ts": "// no matching runner\n",
            f"{gui}/src/demo.test.ts": "// outside the test directory\n",
        },
    )
    head = _commit(repo, "change New UI tests")

    _, targets, failure = plan_changed_tests(repo, parent, head, repo, [2592])
    assert failure is None
    assert targets == [
        tests + "added.test.mjs",
        tests + "added.test.ts",
        tests + "new.browser.mjs",
    ]

    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert (
        bugfix_main(
            [
                "preflight",
                "--repo",
                str(repo),
                "--base",
                parent,
                "--head",
                head,
                "--bug-issues",
                "[2592]",
            ]
        )
        == 0
    )
    assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
        "python": "false",
        "gui": "true",
        "app": "false",
        "browser": "true",
    }


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
@pytest.mark.parametrize("package", ["next", "app"])
def test_2818_node_replay_imports_reporter_as_file_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package: str
) -> None:
    scripts = tmp_path / "scripts with spaces # and %"
    scripts.mkdir()
    shutil.copyfile(
        ci_bugfix_gui.SCRIPTS / "ci_bugfix_node_reporter.mjs",
        scripts / "ci_bugfix_node_reporter.mjs",
    )
    monkeypatch.setattr(ci_bugfix_gui, "SCRIPTS", scripts)
    suffix = ".browser.mjs" if package == "next" else ".test.mjs"
    # Sandbox path, not a checkout input for repository dependency scanning.
    target = "/".join(("gui", package, "tests", f"portable{suffix}"))
    tree = tmp_path / "tree"
    _write_files(
        tree,
        {target: 'import { test } from "node:test";\ntest("portable", () => {});\n'},
    )
    reporter_specifiers: list[str] = []
    original_popen = subprocess.Popen

    def capture_popen(command: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        reporter_specifiers.extend(
            arg.removeprefix("--test-reporter=")
            for arg in command
            if arg.startswith("--test-reporter=")
        )
        return original_popen(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", capture_popen)
    runs = ci_bugfix_gui.run_gui_tests(
        tree,
        "head",
        {target: [{"name": "portable", "line": 2, "column": 1}]},
        timeout=30.0,
    )

    # Node imports custom reporters as ESM, so drive letters must not be schemes.
    assert len(reporter_specifiers) == 1
    assert reporter_specifiers[0].startswith("file:")
    assert "%23" in reporter_specifiers[0]
    assert "%25" in reporter_specifiers[0]
    assert len(runs) == 1
    assert runs[0].exit_code == 0, runs[0].stderr
    assert len(runs[0].passed) == 1
    assert not runs[0].collection_errors


@pytest.fixture(scope="module")
def typescript_entry() -> str:
    if (
        not shutil.which("node")
        or int(
            subprocess.check_output(["node", "--version"], text=True).split(".")[0][1:]
        )
        < 22
    ):
        pytest.skip("requires Node 22+ for native TypeScript tests")
    entry = ROOT / ci_bugfix_gui.GUI_ROOT / "node_modules/typescript/lib/typescript.js"
    if not entry.is_file():
        pytest.skip("requires npm ci in gui/next for the TypeScript parser")
    return f"module.exports = require({json.dumps(str(entry))});\n"


@pytest.mark.parametrize(
    ("suffix", "test_change", "want"),
    [
        pytest.param(
            ".test.ts",
            'test("regression", () => assert.equal(value + 1, 2));',
            "red-green",
            id="added-typescript",
        ),
        pytest.param(
            ".test.mjs",
            'test("context", () => assert.equal(value, 1, "edited"));',
            "red-green",
            id="edited-javascript",
        ),
        pytest.param(
            ".test.ts",
            'test("regression", async () => await import(`../src/${value}.ts`));',
            "red-green-collection",
            id="runtime-import",
        ),
        pytest.param(
            ".test.ts",
            'test("regression", () => assert.ok(value >= 0));',
            "green-green",
            id="green-on-parent",
        ),
        pytest.param(
            ".test.ts",
            'test.skip("context", () => assert.equal(value, 1));',
            "no-head-passes",
            id="unchanged-red-next-to-skipped",
        ),
        pytest.param(
            ".browser.mjs",
            'const name = "dynamic regression"; test(name, () => assert.equal(value, 1));',
            "no-head-passes",
            id="unresolved-browser-filter",
        ),
    ],
)
def test_2607_fixture_repo_replays_only_edited_or_added_node_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
    suffix: str,
    test_change: str,
    want: str,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    gui = "/".join(("gui", "next"))
    source = f"{gui}/src/value.ts"
    test = f"{gui}/tests/value{suffix}"
    imports = (
        'import { test } from "node:test";\n'
        'import assert from "node:assert/strict";\n'
        'import { value } from "../src/value.ts";\n'
    )
    context = 'test("context", () => assert.equal(value, 1));\n'
    _write_files(
        repo,
        {
            source: "export const value = 0;\n",
            f"{gui}/src/1.ts": "export {};\n",
            f"{gui}/package.json": '{"type":"module"}',
            f"{gui}/tests/use-catalogues.mjs": "",
            f"{gui}/tests/unchanged.test.ts": "throw Error('must not run');\n",
            test: imports + context,
            ".gitignore": "node_modules/\n",
        },
    )
    parent = _commit(repo, "GUI code with bug and existing test")
    if want == "red-green" and suffix == ".test.mjs":
        context = ""
    _write_files(
        repo,
        {
            source: "export const value = 1;\n",
            test: imports + context + test_change + "\n",
        },
    )
    head = _commit(repo, "fix GUI and change a test case")

    def seed_parser(tree: Path) -> None:
        _write_files(
            tree, {f"{gui}/node_modules/typescript/index.js": typescript_entry}
        )

    # Use the actual parser and Node reporter without installing GUI packages in mini repos.
    monkeypatch.setattr("scripts.ci_bugfix_red_green.prepare_gui_parser", seed_parser)
    monkeypatch.setattr(
        "scripts.ci_bugfix_red_green.prepare_gui", lambda _tree, _targets: None
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2592])
    assert verdict.targets == (test,)
    assert verdict.classification == want
    if want == "red-green":
        name = "regression" if suffix == ".test.ts" else "context"
        line = 5 if suffix == ".test.ts" else 4
        assert verdict.red_tests == (f"tests/value{suffix}.{line}:1::{name}",)
    else:
        assert not verdict.passed
    assert _worktree_count(repo) == 1


def _seed_gui_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
    parent_files: dict[str, str],
    head_files: dict[str, str | None],
) -> tuple[Path, str, str]:
    repo, _ = _make_fixture_repo(tmp_path)
    gui = "/".join(("gui", "next"))
    _write_files(
        repo,
        {
            f"{gui}/package.json": '{"type":"module"}',
            f"{gui}/tests/use-catalogues.mjs": "",
            ".gitignore": "node_modules/\n",
            **parent_files,
        },
    )
    parent = _commit(repo, "GUI parent")
    _write_files(repo, head_files)
    head = _commit(repo, "GUI head")

    def seed_parser(tree: Path) -> None:
        _write_files(
            tree, {f"{gui}/node_modules/typescript/index.js": typescript_entry}
        )

    monkeypatch.setattr("scripts.ci_bugfix_red_green.prepare_gui_parser", seed_parser)
    monkeypatch.setattr(
        "scripts.ci_bugfix_red_green.prepare_gui", lambda _tree, _targets: None
    )
    return repo, parent, head


@pytest.mark.parametrize(
    ("parent_tests", "head_tests", "want", "want_red"),
    [
        pytest.param(
            {"value.test.ts": 'test("context", () => assert.equal(value, 1));\n'},
            {
                "value.test.ts": None,
                "renamed.test.ts": 'test("context", () => assert.equal(value, 1));\n',
            },
            "no-head-passes",
            (),
            id="file-rename",
        ),
        pytest.param(
            {"value.test.ts": 'test("context", () => assert.equal(value, 1));\n'},
            {
                "value.test.ts": None,
                "renamed.test.ts": (
                    'test("context", () => assert.equal(value, 1));\n'
                    'test("weak", () => assert.ok(value >= 0));\n'
                ),
            },
            "green-green",
            (),
            id="file-rename-with-weak-test",
        ),
        pytest.param(
            {
                "value.test.ts": (
                    'test("keep", () => assert.ok(value >= 0));\n'
                    'test("context", () => assert.equal(value, 1));\n'
                )
            },
            {
                "value.test.ts": 'test("keep", () => assert.ok(value >= 0));\n',
                "moved.test.ts": 'test("context", () => assert.equal(value, 1));\n',
            },
            "no-head-passes",
            (),
            id="cross-file-case-move",
        ),
        pytest.param(
            {
                "value.test.ts": (
                    'test("old title", { timeout: 5000 }, () => {\n'
                    '  assert.equal(value, 1, "msg");\n'
                    "});\n"
                )
            },
            {
                "value.test.ts": (
                    "/* comment */ test('new title', {\n"
                    "  timeout: 5_000,\n"
                    "}, () => {\n"
                    "  // cosmetic edit only\n"
                    "  assert.equal(value, 1, 'msg')\n"
                    "});\n"
                )
            },
            "no-head-passes",
            (),
            id="title-and-cosmetic-only",
        ),
        pytest.param(
            {"value.test.ts": 'test("old title", () => assert.equal(value, 1));\n'},
            {
                "value.test.ts": (
                    'test("new title", () => assert.equal(value, 1, "edited"));\n'
                )
            },
            "red-green",
            ("tests/value.test.ts.4:1::new title",),
            id="title-plus-body-edit",
        ),
        pytest.param(
            {
                "value.test.ts": (
                    'test("typed", () => {\n'
                    "  const actual = value;\n"
                    "  assert.equal(actual, 1);\n"
                    "});\n"
                )
            },
            {
                "value.test.ts": (
                    'test("typed", (): void => {\n'
                    "  type Num = number;\n"
                    "  const actual: Num = value as Num;\n"
                    "  assert.equal<number>(actual!, 1 satisfies number);\n"
                    "});\n"
                )
            },
            "no-head-passes",
            (),
            id="return-type-and-type-only-edit",
        ),
        pytest.param(
            {
                "value.test.ts": (
                    'test("outer", async (t) => {\n'
                    '  await t.test("old child", async (st) => {\n'
                    '    await st.test("old leaf", () => {\n'
                    "      assert.equal(value, 1);\n"
                    "    });\n"
                    "  });\n"
                    "});\n"
                )
            },
            {
                "value.test.ts": (
                    'test("outer", async (t) => {\n'
                    '  await t.test("renamed child", async (st) => {\n'
                    "    await st.test(`renamed leaf`, (): void => {\n"
                    "      assert.equal(value, 1);\n"
                    "    });\n"
                    "  });\n"
                    "});\n"
                )
            },
            "no-head-passes",
            (),
            id="nested-title-only-edit",
        ),
        pytest.param(
            {
                "value.test.ts": (
                    'test("regex", async (t) => {\n'
                    '  assert.equal(/1/.test("1"), true);\n'
                    "});\n"
                )
            },
            {
                "value.test.ts": (
                    'test("regex", async (t) => {\n'
                    "  assert.equal(/1/.test(String(value)), true);\n"
                    "});\n"
                )
            },
            "red-green",
            ("tests/value.test.ts.4:1::regex",),
            id="regexp-test-argument-change-remains-eligible",
        ),
        pytest.param(
            {
                "value.test.ts": (
                    'test("optional call strengthened", () => {\n'
                    "  const subject = { check: value === 1 ? () => true : undefined };\n"
                    "  subject.check?.();\n"
                    "});\n"
                )
            },
            {
                "value.test.ts": (
                    'test("optional call strengthened", () => {\n'
                    "  const subject = { check: value === 1 ? () => true : undefined };\n"
                    "  subject.check();\n"
                    "});\n"
                )
            },
            "red-green",
            ("tests/value.test.ts.4:1::optional call strengthened",),
            id="optional-call-strengthened-to-required-call",
        ),
        pytest.param(
            {
                "value.test.ts": (
                    'test("optional call cosmetic", () => {\n'
                    "  const subject = { check: (x: number) => x === 1 };\n"
                    "  assert.equal(subject.check?.(value), true);\n"
                    "});\n"
                )
            },
            {
                "value.test.ts": (
                    'test("optional call cosmetic", () => {\n'
                    "  const subject = { check: (x: number) => x === 1 };\n"
                    "  assert.equal(subject.check?.(/* comment */ value,), true);\n"
                    "});\n"
                )
            },
            "no-head-passes",
            (),
            id="optional-call-cosmetic-only",
        ),
    ],
)
def test_2607_fixture_repo_ignores_moved_renamed_and_cosmetic_node_edits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
    parent_tests: dict[str, str],
    head_tests: dict[str, str | None],
    want: str,
    want_red: tuple[str, ...],
) -> None:
    gui = "/".join(("gui", "next"))
    imports = (
        'import { test } from "node:test";\n'
        'import assert from "node:assert/strict";\n'
        'import { value } from "../src/value.ts";\n'
    )
    repo, parent, head = _seed_gui_repo(
        tmp_path,
        monkeypatch,
        typescript_entry,
        {
            f"{gui}/src/value.ts": "export const value = 0;\n",
            **{
                f"{gui}/tests/{name}": imports + body
                for name, body in parent_tests.items()
            },
        },
        {
            f"{gui}/src/value.ts": "export const value = 1;\n",
            **{
                f"{gui}/tests/{name}": None if body is None else imports + body
                for name, body in head_tests.items()
            },
        },
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2592])
    assert verdict.classification == want
    if want == "red-green":
        assert verdict.passed
        assert verdict.red_tests == want_red
    else:
        assert not verdict.passed
    assert _worktree_count(repo) == 1


@pytest.mark.parametrize(
    ("body", "want"),
    [
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  for (const locale of ["en-US", "de"]) {\n'
            "    await t.test(locale, () => {\n"
            '      if (locale === "de") assert.equal(value, 1);\n'
            "    });\n"
            "  }\n"
            "});\n",
            "red-green",
            id="nested-assertion-red-green",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("en-US", () => assert.ok(true));\n'
            '  await t.test("de", (st) => {\n'
            '    if (value === 1) { st.skip("skipped on head"); return; }\n'
            "    assert.equal(value, 1);\n"
            "  });\n"
            "});\n",
            "green-green-skipped",
            id="parent-red-child-skipped-on-head",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("en-US", () => assert.ok(true));\n'
            "  if (value === 0) {\n"
            '    await t.test("de", () => assert.equal(value, 1));\n'
            "  }\n"
            "});\n",
            "green-green",
            id="parent-red-child-omitted-on-head",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("check", () => assert.ok(true));\n'
            "  if (value === 0) {\n"
            '    await t.test("check", () => assert.equal(value, 1));\n'
            "  }\n"
            "});\n",
            "green-green",
            id="same-named-sibling-second-omitted-on-head",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("a :: b", () => assert.ok(true));\n'
            "  if (value === 0) {\n"
            '    await t.test("a", async (st) => {\n'
            '      await st.test("b", () => assert.equal(value, 1));\n'
            "    });\n"
            "  }\n"
            "});\n",
            "green-green",
            id="literal-separator-title-no-collision",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            "  const items = value === 0 ? [0, 1] : [0];\n"
            "  for (const item of items) {\n"
            '    await t.test("check", () => {\n'
            "      if (item === 1) assert.equal(value, 1);\n"
            "    });\n"
            "  }\n"
            "});\n",
            "green-green",
            id="duplicate-loop-invocations-ambiguous",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  const modes = value === 0 ? ["first", "second"] : ["second"];\n'
            "  for (const mode of modes) {\n"
            '    await t.test("mid", async (st) => {\n'
            '      if (mode === "first" || value === 1) {\n'
            '        await st.test("leaf", () => assert.equal(value, 1));\n'
            "      } else {\n"
            '        await st.test("other", () => assert.ok(true));\n'
            "      }\n"
            "    });\n"
            "  }\n"
            "});\n",
            "green-green",
            id="duplicate-container-subtests-failed-and-pass-ambiguous",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  const modes = value === 0 ? ["first", "second"] : ["second"];\n'
            "  for (const mode of modes) {\n"
            '    await t.test("mid", async (st) => {\n'
            '      if (mode === "first") {\n'
            '        await st.test("leafA", () => assert.equal(value, 1));\n'
            "      } else {\n"
            '        await st.test("leafB", () => assert.equal(value, 1));\n'
            "      }\n"
            "    });\n"
            "  }\n"
            "});\n",
            "green-green",
            id="duplicate-container-both-subtests-failed-ambiguous",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("de", () => assert.equal(value, 1));\n'
            '  if (value === 1) t.skip("skipped outer after child");\n'
            "});\n",
            "no-head-passes",
            id="outer-skipped-after-child-passes",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("mid", async (st) => {\n'
            '    await st.test("leaf", () => assert.equal(value, 1));\n'
            '    if (value === 1) st.skip("skipped mid after leaf");\n'
            "  });\n"
            "});\n",
            "green-green-skipped",
            id="mid-ancestor-skipped-after-leaf-passes",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("de", () => assert.equal(value, 1));\n'
            '  if (value === 0) t.skip("skipped outer after parent child failed");\n'
            "});\n",
            "parent-skipped",
            id="parent-outer-skipped-after-child-fails",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  for (const locale of ["en-US", "de"]) {\n'
            "    await t.test(locale, (st) => {\n"
            '      if (value === 0) { st.skip("missing on parent"); return; }\n'
            "      assert.equal(value, 1);\n"
            "    });\n"
            "  }\n"
            "});\n",
            "parent-skipped",
            id="nested-skipped-child",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("de", { todo: true }, () => assert.equal(value, 1));\n'
            "});\n",
            "green-green-skipped",
            id="nested-todo-child",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("de", { timeout: 25 }, async () => {\n'
            "    if (value === 0) await new Promise((r) => setTimeout(r, 200));\n"
            "    assert.equal(value, 1);\n"
            "  });\n"
            "});\n",
            "parent-timeout",
            id="nested-timeout-child",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  t.before(() => { if (value === 0) throw new Error("setup failed"); });\n'
            '  await t.test("de", () => assert.equal(value, 1));\n'
            "});\n",
            "red-green-collection",
            id="nested-before-hook-error",
        ),
        pytest.param(
            'test("outer parity", async (t) => {\n'
            '  await t.test("de", async () => { await import(`../src/${value}.mjs`); });\n'
            "});\n",
            "red-green-collection",
            id="nested-import-error",
        ),
    ],
)
def test_2607_fixture_repo_attributes_nested_subtest_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
    body: str,
    want: str,
) -> None:
    gui = "/".join(("gui", "next"))
    test = f"{gui}/tests/nested.browser.mjs"
    imports = (
        'import { test } from "node:test";\n'
        'import assert from "node:assert/strict";\n'
        'import { value } from "../src/value.mjs";\n'
    )
    sibling = 'test("untouched sibling", () => { throw new Error("filtered out"); });\n'
    repo, parent, head = _seed_gui_repo(
        tmp_path,
        monkeypatch,
        typescript_entry,
        {
            f"{gui}/src/value.mjs": "export const value = 0;\n",
            f"{gui}/src/1.mjs": "export const ok = true;\n",
            test: imports + sibling,
        },
        {
            f"{gui}/src/value.mjs": "export const value = 1;\n",
            test: imports + sibling + body,
        },
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2592])
    assert verdict.targets == (test,)
    assert verdict.classification == want
    if want == "red-green":
        assert verdict.passed
        assert verdict.red_tests == (
            "tests/nested.browser.mjs.5:1::outer parity :: de",
        )
    else:
        assert not verdict.passed
    assert _worktree_count(repo) == 1


def test_2607_helper_declared_subtests_inherit_outer_ancestry_and_file_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
) -> None:
    gui = "/".join(("gui", "next"))
    test = f"{gui}/tests/helper-parent.browser.mjs"
    helper_a = (
        'import assert from "node:assert/strict";\n'
        'import { value } from "../src/value.mjs";\n'
        "export async function runHelperA(t) {\n"
        '  await t.test("helper check", () => {\n'
        "    assert.equal(value, 1);\n"
        "  });\n"
        "}\n"
    )
    helper_b = (
        'import assert from "node:assert/strict";\n'
        'import { value } from "../src/value.mjs";\n'
        "export async function runHelperB(t) {\n"
        '  await t.test("helper check", () => {\n'
        "    assert.ok(value >= 0);\n"
        "  });\n"
        "}\n"
    )
    repo, parent, head = _seed_gui_repo(
        tmp_path / "genuine",
        monkeypatch,
        typescript_entry,
        {
            f"{gui}/src/value.mjs": "export const value = 0;\n",
            f"{gui}/tests/helper-a.mjs": helper_a,
        },
        {
            f"{gui}/src/value.mjs": "export const value = 1;\n",
            test: (
                'import { test } from "node:test";\n'
                'import { runHelperA } from "./helper-a.mjs";\n'
                'test("outer parity", async (t) => {\n'
                "  await runHelperA(t);\n"
                "});\n"
            ),
        },
    )
    repo_diff, parent_diff, head_diff = _seed_gui_repo(
        tmp_path / "distinct-helpers",
        monkeypatch,
        typescript_entry,
        {
            f"{gui}/src/value.mjs": "export const value = 0;\n",
            f"{gui}/tests/helper-a.mjs": helper_a,
            f"{gui}/tests/helper-b.mjs": helper_b,
        },
        {
            f"{gui}/src/value.mjs": "export const value = 1;\n",
            test: (
                'import { test } from "node:test";\n'
                'import { value } from "../src/value.mjs";\n'
                'import { runHelperA } from "./helper-a.mjs";\n'
                'import { runHelperB } from "./helper-b.mjs";\n'
                'test("outer parity", async (t) => {\n'
                "  if (value === 0) await runHelperA(t);\n"
                "  else await runHelperB(t);\n"
                "});\n"
            ),
        },
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        verdict_fut = pool.submit(
            verify_red_green, repo=repo, base=parent, head=head, bug_issues=[2592]
        )
        diff_fut = pool.submit(
            verify_red_green,
            repo=repo_diff,
            base=parent_diff,
            head=head_diff,
            bug_issues=[2592],
        )
        verdict = verdict_fut.result()
        diff_verdict = diff_fut.result()
    assert verdict.passed, verdict.summary
    assert verdict.classification == "red-green"
    assert verdict.red_tests == (
        "tests/helper-parent.browser.mjs.3:1::outer parity :: helper check",
    )
    assert _worktree_count(repo) == 1
    assert not diff_verdict.passed
    assert diff_verdict.classification == "green-green"
    assert _worktree_count(repo_diff) == 1


def test_2607_retained_case_in_file_a_does_not_suppress_new_same_body_case_in_file_b(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
) -> None:
    gui = "/".join(("gui", "next"))
    body = (
        'import { test } from "node:test";\nimport assert from "node:assert/strict";\n'
    )
    case = 'test("shared assertion", () => assert.equal(subject(), 1));\n'
    repo, parent, head = _seed_gui_repo(
        tmp_path,
        monkeypatch,
        typescript_entry,
        {
            f"{gui}/src/a.ts": "export const subject = () => 1;\n",
            f"{gui}/src/b.ts": "export const subject = () => 0;\n",
            f"{gui}/tests/a.test.ts": body
            + 'import { subject } from "../src/a.ts";\n'
            + case,
        },
        {
            f"{gui}/src/b.ts": "export const subject = () => 1;\n",
            # Touch file A cosmetically so both files are in the diff.
            f"{gui}/tests/a.test.ts": body
            + 'import { subject } from "../src/a.ts";\n'
            + "// retained in file A\n"
            + case,
            f"{gui}/tests/b.test.ts": body
            + 'import { subject } from "../src/b.ts";\n'
            + case,
        },
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2592])
    assert verdict.passed, verdict.summary
    assert verdict.classification == "red-green"
    assert verdict.red_tests == ("tests/b.test.ts.4:1::shared assertion",)
    assert _worktree_count(repo) == 1


def test_2607_preview_early_exit_with_nonempty_stderr_cannot_supply_red(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
) -> None:
    gui = "/".join(("gui", "next"))
    preview_src = (ROOT / ci_bugfix_gui.GUI_TEST_ROOT / "preview.mjs").read_text(
        encoding="utf-8"
    )
    preview_bundle_src = (
        ROOT / ci_bugfix_gui.GUI_TEST_ROOT / "preview-bundle.mjs"
    ).read_text(encoding="utf-8")
    vite_cache_src = (ROOT / ci_bugfix_gui.GUI_TEST_ROOT / "vite-cache.mjs").read_text(
        encoding="utf-8"
    )
    dev_broken = (
        'process.stderr.write("ReferenceError: brokenDev is not defined\\n");\n'
        "process.exit(1);\n"
    )
    dev_ready = (
        'import { createServer } from "node:http";\n'
        "const server = createServer((req, res) => {\n"
        '  res.writeHead(req.url === "/v1/library" ? 200 : 404);\n'
        '  res.end("ok");\n'
        "});\n"
        'server.listen(0, "127.0.0.1", () => {\n'
        "  const { port } = server.address();\n"
        '  process.send?.({ type: "ready", port });\n'
        "});\n"
    )
    browser_test = (
        'import { test } from "node:test";\n'
        'import assert from "node:assert/strict";\n'
        'import { startPreview } from "./preview.mjs";\n'
        'test("preview startup", async (t) => {\n'
        '  const url = await startPreview(t, ["--cache-dir", "."], {}, { attempts: 10, startRetries: 1 });\n'
        "  const res = await fetch(`${url}/v1/library`);\n"
        "  assert.equal(res.status, 200);\n"
        "});\n"
    )
    repo, parent, head = _seed_gui_repo(
        tmp_path,
        monkeypatch,
        typescript_entry,
        {
            f"{gui}/tests/preview.mjs": preview_src,
            f"{gui}/tests/preview-bundle.mjs": preview_bundle_src,
            f"{gui}/tests/vite-cache.mjs": vite_cache_src,
            f"{gui}/scripts/dev.mjs": dev_broken,
        },
        {
            f"{gui}/scripts/dev.mjs": dev_ready,
            f"{gui}/tests/preview-crash.browser.mjs": browser_test,
        },
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2592])
    assert not verdict.passed
    assert verdict.classification == "red-green-collection"
    assert verdict.red_tests == ()
    assert _worktree_count(repo) == 1


@pytest.mark.parametrize(
    ("throw_body", "want"),
    [
        pytest.param(
            "const error = new Error(\"locator.click: Timeout 30000ms exceeded.\\nCall log:\\n  - waiting for getByRole('link')\");\n"
            'error.name = "TimeoutError";\n'
            "throw error;\n",
            "parent-timeout",
            id="direct-playwright-timeout",
        ),
        pytest.param(
            'const timeoutErr = new Error("locator.fill: Timeout 6000ms exceeded.");\n'
            'timeoutErr.name = "TimeoutError";\n'
            'throw new Error("snapshot", { cause: timeoutErr });\n',
            "parent-timeout",
            id="wrapped-playwright-timeout-cause-chain",
        ),
        pytest.param(
            'const timeoutErr = new Error("locator.fill: Timeout 6000ms exceeded.");\n'
            'timeoutErr.name = "TimeoutError";\n'
            'const mid = new Error("mid", { cause: timeoutErr });\n'
            "timeoutErr.cause = mid;\n"
            'throw new Error("snapshot", { cause: mid });\n',
            "parent-timeout",
            id="cyclic-cause-chain-timeout",
        ),
        pytest.param(
            'const previewErr = new Error("dev server exited");\n'
            'previewErr.name = "PreviewSetupError";\n'
            'previewErr.code = "ERR_PREVIEW_SETUP";\n'
            'throw new Error("snapshot", { cause: previewErr });\n',
            "red-green-collection",
            id="wrapped-preview-setup-cause-chain",
        ),
    ],
)
def test_2607_browser_playwright_timeout_cannot_supply_red(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
    throw_body: str,
    want: str,
) -> None:
    gui = "/".join(("gui", "next"))
    repo, parent, head = _seed_gui_repo(
        tmp_path,
        monkeypatch,
        typescript_entry,
        {f"{gui}/src/value.mjs": "export const value = 0;\n"},
        {
            f"{gui}/src/value.mjs": "export const value = 1;\n",
            f"{gui}/tests/timeout.browser.mjs": (
                'import { test } from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { value } from "../src/value.mjs";\n'
                'test("locator click times out on parent", () => {\n'
                "  if (value === 0) {\n"
                f"    {throw_body}"
                "  }\n"
                "  assert.equal(value, 1);\n"
                "});\n"
            ),
        },
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2592])
    assert not verdict.passed
    assert verdict.classification == want
    assert verdict.red_tests == ()
    assert _worktree_count(repo) == 1


def test_2607_assertion_error_with_timeout_text_stays_assertion_red(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
) -> None:
    gui = "/".join(("gui", "next"))
    repo, parent, head = _seed_gui_repo(
        tmp_path,
        monkeypatch,
        typescript_entry,
        {f"{gui}/src/value.mjs": 'export const actual = "wrong diagnostic";\n'},
        {
            f"{gui}/src/value.mjs": 'export const actual = "Timeout 30000ms exceeded";\n',
            f"{gui}/tests/timeout-text.test.mjs": (
                'import { test } from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { actual } from "../src/value.mjs";\n'
                'test("preserves timeout diagnostic message", () => {\n'
                '  assert.equal(actual, "Timeout 30000ms exceeded");\n'
                "});\n"
            ),
        },
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2592])
    assert verdict.passed, verdict.summary
    assert verdict.classification == "red-green"
    assert verdict.red_tests == (
        "tests/timeout-text.test.mjs.4:1::preserves timeout diagnostic message",
    )
    assert _worktree_count(repo) == 1


@pytest.mark.parametrize(
    ("parent_files", "head_files", "want", "want_red"),
    [
        pytest.param(
            {"src/broken.mjs": "export const = 1;\n"},
            {
                "src/broken.mjs": "export const value = 1;\n",
                "tests/dyn-syntax.test.mjs": (
                    'import { test } from "node:test";\n'
                    'test("dynamically imports broken module", async () => {\n'
                    '  await import("../src/broken.mjs");\n'
                    "});\n"
                ),
            },
            "red-green-collection",
            (),
            id="dynamic-import-esm-syntax-error",
        ),
        pytest.param(
            {"src/broken.ts": "export const = 1;\n"},
            {
                "src/broken.ts": "export const value: number = 1;\n",
                "tests/dyn-syntax.test.ts": (
                    'import { test } from "node:test";\n'
                    'test("dynamically imports broken ts module", async () => {\n'
                    '  await import("../src/broken.ts");\n'
                    "});\n"
                ),
            },
            "red-green-collection",
            (),
            id="dynamic-import-ts-syntax-error",
        ),
        pytest.param(
            {"src/data.json": "{bad\n"},
            {
                "src/data.json": '{"ok": true}\n',
                "tests/dyn-json.test.mjs": (
                    'import { test } from "node:test";\n'
                    'test("dynamically imports broken json module", async () => {\n'
                    '  await import("../src/data.json", { with: { type: "json" } });\n'
                    "});\n"
                ),
            },
            "red-green-collection",
            (),
            id="dynamic-import-json-module-syntax-error",
        ),
        pytest.param(
            {"src/payload.mjs": 'export const raw = "{bad";\n'},
            {
                "src/payload.mjs": "export const raw = '{\"ok\":true}';\n",
                "tests/json-parse.test.mjs": (
                    'import { test } from "node:test";\n'
                    'import assert from "node:assert/strict";\n'
                    'import { raw } from "../src/payload.mjs";\n'
                    'test("parses JSON payload", () => {\n'
                    "  assert.deepEqual(JSON.parse(raw), { ok: true });\n"
                    "});\n"
                ),
            },
            "red-green",
            ("tests/json-parse.test.mjs.4:1::parses JSON payload",),
            id="genuine-json-parse-syntax-error-stays-red",
        ),
        pytest.param(
            {"src/eval-json.mjs": 'export const parsed = JSON.parse("{bad");\n'},
            {
                "src/eval-json.mjs": (
                    "export const parsed = JSON.parse('{\"ok\":true}');\n"
                ),
                "tests/eval-json.test.mjs": (
                    'import { test } from "node:test";\n'
                    'import assert from "node:assert/strict";\n'
                    'test("evaluates valid module calling JSON.parse", async () => {\n'
                    '  const { parsed } = await import("../src/eval-json.mjs");\n'
                    "  assert.equal(parsed.ok, true);\n"
                    "});\n"
                ),
            },
            "red-green",
            (
                "tests/eval-json.test.mjs.3:1::"
                "evaluates valid module calling JSON.parse",
            ),
            id="top-level-json-parse-in-imported-module-stays-red",
        ),
    ],
)
def test_2607_dynamic_import_syntax_error_is_load_error_while_json_parse_stays_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
    parent_files: dict[str, str],
    head_files: dict[str, str],
    want: str,
    want_red: tuple[str, ...],
) -> None:
    gui = "/".join(("gui", "next"))
    repo, parent, head = _seed_gui_repo(
        tmp_path,
        monkeypatch,
        typescript_entry,
        {f"{gui}/{rel}": content for rel, content in parent_files.items()},
        {f"{gui}/{rel}": content for rel, content in head_files.items()},
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2592])
    assert verdict.classification == want
    if want == "red-green":
        assert verdict.passed, verdict.summary
        assert verdict.red_tests == want_red
    else:
        assert not verdict.passed
        assert verdict.red_tests == ()
    assert _worktree_count(repo) == 1


def _pid_is_alive(pid: int) -> bool:
    if sys.platform == "win32":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return f'"{pid}"' in result.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_2607_node_replay_timeout_terminates_spawned_child_processes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
) -> None:
    assert typescript_entry
    gui = "/".join(("gui", "next"))
    tree = tmp_path / "tree"
    pid_file = tmp_path / "spawned-children.json"
    _write_files(
        tree,
        {
            f"{gui}/package.json": '{"type":"module"}',
            f"{gui}/tests/use-catalogues.mjs": "",
            f"{gui}/tests/hang.test.mjs": (
                'import { spawn } from "node:child_process";\n'
                'import { renameSync, writeFileSync } from "node:fs";\n'
                'import { test } from "node:test";\n'
                'test("hangs with children", async () => {\n'
                "  const child = spawn(\n"
                '    process.execPath, ["-e", \'process.on("SIGTERM", () => {}); setInterval(() => {}, 1000);\'],\n'
                '    { stdio: "ignore" }\n'
                "  );\n"
                "  const detached = spawn(\n"
                '    process.execPath, ["-e", "setInterval(() => {}, 1000);"],\n'
                '    { detached: process.platform !== "win32", stdio: "ignore" }\n'
                "  );\n"
                f"  const target = {json.dumps(str(pid_file))};\n"
                "  writeFileSync(`${target}.tmp`, JSON.stringify([child.pid, detached.pid]));\n"
                "  renameSync(`${target}.tmp`, target);\n"
                "  await new Promise(() => {});\n"
                "});\n"
            ),
        },
    )

    observed: dict[str, Any] = {}

    class TriggerTimeoutOnceChildrenStart(subprocess.Popen[str]):
        def communicate(
            self, input: str | None = None, timeout: float | None = None
        ) -> tuple[str, str]:
            if observed.get("triggered"):
                return super().communicate(input=input, timeout=timeout)
            observed["triggered"] = True
            deadline = time.monotonic() + 30.0
            while not pid_file.is_file():
                if self.poll() is not None:
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError("spawned children did not record their pids")
                time.sleep(0.02)
            assert pid_file.is_file()
            pids = [
                int(pid) for pid in json.loads(pid_file.read_text(encoding="utf-8"))
            ]
            observed["pids"] = pids
            observed["alive_before"] = [_pid_is_alive(pid) for pid in pids]
            return super().communicate(input=input, timeout=0.05)

    monkeypatch.setattr(subprocess, "Popen", TriggerTimeoutOnceChildrenStart)
    try:
        runs = ci_bugfix_gui.run_gui_tests(
            tree,
            "parent",
            {
                f"{gui}/tests/hang.test.mjs": [
                    {"name": "hangs with children", "line": 4, "column": 1}
                ]
            },
            timeout=30.0,
        )
        assert len(runs) == 1
        assert runs[0].timed_out is True
        assert runs[0].exit_code == -1
        pids = observed["pids"]
        assert len(pids) == 2
        assert observed["alive_before"] == [True, True]
        assert [_pid_is_alive(pid) for pid in pids] == [False, False]
    finally:
        for pid in observed.get("pids", ()):
            if isinstance(pid, int) and _pid_is_alive(pid):
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                else:
                    try:
                        from scripts.safe_kill import safe_kill_pid

                        safe_kill_pid(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


def _locked_local_node_dependency(root: str, name: str, script: str) -> dict[str, str]:
    dep = {"name": name, "version": "0.0.0"}
    project = {"name": "fixture", "dependencies": {name: "file:./local"}}
    lock = {
        "name": "fixture",
        "lockfileVersion": 3,
        "packages": {
            "": project,
            "local": dep,
            f"node_modules/{name}": {"resolved": "local", "link": True},
        },
    }
    return {
        f"{root}/package.json": json.dumps(project),
        f"{root}/package-lock.json": json.dumps(lock),
        f"{root}/local/package.json": json.dumps(dep),
        f"{root}/local/index.js": script,
    }


def test_2607_browser_replay_installs_each_trees_locked_app_dependencies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
) -> None:
    if not shutil.which("npm"):
        pytest.skip("requires npm for locked dependency installation")
    repo, _ = _make_fixture_repo(tmp_path)
    app = "/".join(("gui", "app"))
    picker = ci_bugfix_gui.PRODUCTION_PICKER
    _write_files(
        repo,
        {
            ".gitignore": "node_modules/\n",
            **_locked_local_node_dependency(
                str(ci_bugfix_gui.GUI_ROOT), "typescript", typescript_entry
            ),
            **_locked_local_node_dependency(app, "app-build", "module.exports = 0;\n"),
        },
    )
    parent = _commit(repo, "lock local packages for the GUI and app")
    _write_files(
        repo,
        {
            f"{app}/local/index.js": "module.exports = 1;\n",
            picker: (
                'import { before, test } from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { createRequire } from "node:module";\n'
                "let built;\n"
                'before(() => { built = createRequire(new URL("../../app/package.json", import.meta.url))("app-build"); });\n'
                'test("picker (production app)", () => assert.equal(built, 1));\n'
            ),
        },
    )
    head = _commit(repo, "fix the app and add a picker regression")
    setup = ci_bugfix_gui._setup

    def setup_without_chromium(command: list[str], cwd: Path, **kwargs: Any) -> str:
        if command == ["node", "node_modules/playwright/cli.js", "install", "chromium"]:
            return (
                ""  # Test the real npm and replay paths without downloading Chromium.
            )
        return setup(command, cwd, **kwargs)

    monkeypatch.setattr(ci_bugfix_gui, "_setup", setup_without_chromium)
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2592])
    assert verdict.passed, verdict.summary
    assert verdict.red_tests == (
        "tests/web-path-picker.browser.mjs.6:1::picker (production app)",
    )


def test_2290_fixture_repo_detects_red_to_green_and_runs_only_changed_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_setup(*_args: object) -> None:
        pytest.fail("Python-only replay must not set up GUI tools")

    monkeypatch.setattr("scripts.ci_bugfix_red_green.prepare_gui", unexpected_setup)
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_positive_sum():\n"
                "    assert add(2, 3) == 5\n"
            ),
        },
    )
    head = _commit(repo, "fix add and add regression test")

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[123],
    )
    assert verdict.passed is True, verdict.summary
    assert verdict.classification == "red-green", verdict.summary
    assert verdict.targets == ("tests/test_calc.py::test_positive_sum",)
    assert any("test_positive_sum" in item for item in verdict.red_tests), (
        verdict.summary
    )
    assert _worktree_count(repo) == 1


@pytest.mark.parametrize("reproduces", [True, False])
def test_2290_fixture_repo_same_file_worker_children(
    tmp_path: Path, reproduces: bool
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    path = "tests/test_workers.py"
    original = "def _worker_children(child):\n    return [child.status()]\n"
    fixed = (
        "def _worker_children(child):\n"
        "    try:\n        return [child.status()]\n"
        "    except ProcessLookupError:\n        return []\n"
    )
    # A separate fixture error on the parent must not supply the matching red.
    setup = (
        "import pytest\n"
        "class MockChild:\n    def status(self): raise ProcessLookupError\n"
        "@pytest.fixture\ndef worker():\n    return _worker_children(MockChild())\n"
        "def test_existing():\n    pass\n"
    )
    _write_files(repo, {path: setup + original})
    base = _commit(repo, "worker may exit during inspection")
    cases = "[False, True]" if reproduces else "[False]"
    imports = "from unittest.mock import Mock\n"
    tests = (
        f"@pytest.mark.parametrize('gone', {cases})\n"
        "def test_inspection(gone):\n"
        "    child = Mock()\n    child.status.return_value = 'live'\n"
        "    if gone: child.status.side_effect = ProcessLookupError\n"
        "    assert _worker_children(child) == ([] if gone else ['live'])\n"
    )
    setup_test = (
        "def test_setup(worker):\n    assert _worker_children(MockChild()) == worker\n"
    )
    _write_files(
        repo,
        {
            path: imports + setup + fixed + tests + setup_test,
            "tests/test_other.py": "def test_other(): pass\n",
        },
    )
    head = _commit(repo, "ignore a disappearing child (#2910)")
    verdict = verify_red_green(repo=repo, base=base, head=head)
    assert verdict.passed is reproduces, verdict.summary
    assert verdict.targets == (
        "tests/test_other.py",
        path + "::test_inspection",
        path + "::test_setup",
    )
    assert verdict.red_tests == (
        ("tests.test_workers::test_inspection[True]",) if reproduces else ()
    )
    assert "_worker_children" in verdict.summary
    if reproduces:
        assert "red came from parent helper(s) _worker_children" in verdict.summary
    overlay = bugfix_red_green_mod._same_file_overlay(
        setup + original, imports + setup + fixed + tests + setup_test
    )
    assert overlay.source.decode() == imports + setup + original + tests + setup_test
    if not reproduces:
        assert "setup/teardown" in verdict.summary
        _write_files(repo, {path: imports + setup + fixed + tests})
        weak = _commit(repo, "only inspect live children")
        verdict = verify_red_green(repo=repo, base=base, head=weak)
        assert not verdict.passed and verdict.classification == "green-green"


def test_2290_fixture_repo_same_file_overlay_rejects_indirect_fixture_errors(
    tmp_path: Path,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    path = "tests/test_items.py"
    # Only the unchanged conftest connects the two changed modules.
    _write_files(
        repo,
        {
            path: "def first(items): return items[0]\n",
            "tests/conftest.py": (
                "import pytest\n"
                "from test_items import first\n"
                "@pytest.fixture\ndef empty():\n    return first([])\n"
                "@pytest.fixture\ndef cleanup():\n    yield\n    first([])\n"
            ),
        },
    )
    base = _commit(repo, "fixtures inspect empty lists")
    _write_files(
        repo,
        {
            path: (
                "def first(items): return items[0] if items else None\n"
                "def test_nonempty(): assert first([1]) == 1\n"
            ),
            "tests/test_consumer.py": (
                "def test_setup(empty): assert empty is None\n"
                "class TestConsumer:\n    def test_teardown(self, cleanup): pass\n"
            ),
        },
    )
    head = _commit(repo, "handle empty lists but directly test only a nonempty list")
    verdict = verify_red_green(repo=repo, base=base, head=head)
    assert not verdict.passed, verdict.summary
    assert verdict.classification == "parent-error", verdict.summary
    assert verdict.red_tests == ()
    assert path + "::test_nonempty" in verdict.targets
    assert {error.partition(":")[0] for error in verdict.collection_errors} == {
        "test_setup",
        "test_teardown",
    }


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("def test_old(): pass", "def test_old(): assert True", "existing test"),
        (
            "@pytest.fixture\ndef f(): pass",
            "@pytest.fixture\ndef f(): return 1",
            "fixture",
        ),
        ("import os", "import os\nimport sys as os", "import rebinds os"),
        ("FLAG = 0", "FLAG = 1", "module statement"),
        ("def setUpModule(): pass", "def setUpModule(): return 1", "hook setUpModule"),
        (
            "def tearDownModule(): pass",
            "def tearDownModule(): return 1",
            "hook tearDownModule",
        ),
    ],
)
def test_2290_fixture_repo_unsupported_same_file_overlay(
    tmp_path: Path, old: str, new: str, reason: str
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    path = "tests/test_calc.py"
    before = f"import pytest\n{old}\ndef helper(): return 0\n"
    after = (
        f"import pytest\n{new}\ndef helper(): return 1\n"
        "def test_new():\n    assert helper()\n"
    )
    if reason.startswith("hook "):
        after += f"    {reason.removeprefix('hook ')}()\n"
    _write_files(repo, {path: before})
    base = _commit(repo, "old helper")
    _write_files(repo, {path: after})
    head = _commit(repo, "ambiguous same-file change")
    verdict = verify_red_green(repo=repo, base=base, head=head)
    assert not verdict.passed and verdict.classification == "green-green"
    assert verdict.targets == (path,)
    assert "same-file overlay unavailable" in verdict.summary
    assert reason in verdict.summary


@pytest.mark.parametrize("product_fixed", [False, True])
def test_2290_fixture_repo_product_change_refuses_same_file_overlay(
    tmp_path: Path, product_fixed: bool
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    path = "tests/test_helper.py"
    _write_files(repo, {path: "def helper(): return 0\n"})
    base = _commit(repo, "old test helper")
    _write_files(
        repo,
        {
            "src/demo/calc.py": "def add(a, b): return a + b\n",
            path: (
                ("from demo.calc import add\n" if product_fixed else "")
                + "def helper(): return 1\n"
                "def test_helper(): assert helper() == 1\n"
                + (
                    "def test_product(): assert add(2, 3) == 5 and helper() == 1\n"
                    if product_fixed
                    else ""
                )
            ),
        },
    )
    head = _commit(repo, "product change and helper edit")
    verdict = verify_red_green(repo=repo, base=base, head=head)
    assert verdict.passed is product_fixed, verdict.summary
    assert verdict.targets == (path,)
    assert verdict.classification == ("red-green" if product_fixed else "green-green")
    assert verdict.red_tests == (
        ("tests.test_helper::test_product",) if product_fixed else ()
    )
    assert (
        "same-file overlay unavailable: non-test files changed, so the helper "
        "could be setup rather than the fix; using whole file."
    ) in verdict.summary
    assert "red came from parent helper" not in verdict.summary


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        (
            "class C:\n    def helper(): return 0\n",
            "class C:\n    def helper(): return 1\n",
            "no changed ordinary",
        ),
        (
            "if True:\n    def helper(): return 0\n",
            "if True:\n    def helper(): return 1\n",
            "no changed ordinary",
        ),
        ("def helper(): return 0\n", "", "no changed ordinary"),
        (
            "def helper(): return 0\n",
            "def renamed(): return 1\n",
            "no changed ordinary",
        ),
        (
            "def helper(): return 0\n",
            "def helper(value=1): return value\n",
            "changed helper signature",
        ),
        (
            "def helper(): return 0\n",
            "def helper(): return 1\ndef test_new(helper): assert helper()\n",
            "ambiguous binding",
        ),
        (
            "def helper(): return 0\n",
            "def helper(): return 1\ndef helper(): return 2\n",
            "extra module statement",
        ),
        (
            "def helper(): return 0\n",
            "def helper(): return 1\n@pytest.mark.slow\ndef test_new(): assert helper()\n",
            "unsupported decorator",
        ),
        (
            "def helper(): return 0\n",
            "def helper(): return 1\ndef test_new():\n    indirect = helper\n    assert indirect()\n",
            "does not directly call",
        ),
        (
            "def helper(): return 0\n",
            "def helper(): return 1\ndef test_new():\n    def nested(): return helper()\n    assert nested()\n",
            "does not directly call",
        ),
        (
            "def helper(): return 0\n",
            "from __future__ import annotations\ndef helper(): return 1\n",
            "changed future import",
        ),
        (
            "def helper(): return 0\n",
            "from sys import *\ndef helper(): return 1\n",
            "import rebinds",
        ),
    ],
    ids=[
        "class",
        "conditional",
        "deleted",
        "renamed",
        "signature",
        "local-shadow",
        "duplicate",
        "decorator",
        "indirect",
        "nested",
        "future-import",
        "star-import",
    ],
)
def test_2290_same_file_overlay_rejects_ambiguous_shapes(
    before: str, after: str, reason: str
) -> None:
    if "def test_new" not in after:
        after += "def test_new(): assert helper()\n"
    with pytest.raises(ValueError, match=reason):
        bugfix_red_green_mod._same_file_overlay(before, after)


@pytest.mark.parametrize("new_test", [False, True])
def test_2290_plan_ordinary_fixture_edit_has_no_overlay_note(
    tmp_path: Path, new_test: bool
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    path = "tests/test_fixture.py"
    source = "import pytest\n@pytest.fixture\ndef fixture(): return 0\n"
    _write_files(repo, {path: source})
    base = _commit(repo, "old fixture")
    after = source.replace("return 0", "return 1")
    if new_test:
        after += "def test_new(fixture): assert fixture == 1\n"
    _write_files(repo, {path: after})
    head = _commit(repo, "change fixture")
    plan = bugfix_red_green_mod._OverlayPlan()
    _, targets, _ = plan_changed_tests(repo, base, head, repo, [], plan)
    assert targets == [path]
    assert not plan.modules
    assert not plan.notes


@pytest.mark.parametrize(
    ("other", "contents", "cap", "reason"),
    [
        ("tests/conftest.py", "", 50, "changed test setup or helper"),
        ("conftest.py", "", 50, "non-test files changed"),
        ("tests/test_other.py", "import test_helper\n", 50, "possible test dependency"),
        ("tests/test_other.py", "def test_other(): pass\n", 2, "target cap"),
    ],
    ids=["shared-setup", "root-setup", "cross-module", "target-cap"],
)
def test_2290_plan_same_file_overlay_refuses_shared_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    other: str,
    contents: str,
    cap: int,
    reason: str,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    path = "tests/test_helper.py"
    _write_files(repo, {path: "def helper(): return 0\n"})
    base = _commit(repo, "old helper")
    _write_files(
        repo,
        {
            path: (
                "def helper(): return 1\n"
                "def test_one(): assert helper() == 1\n"
                "def test_two(): assert helper() != 0\n"
            ),
            other: contents,
        },
    )
    head = _commit(repo, "helper fix with shared changes")
    monkeypatch.setattr(bugfix_red_green_mod, "MAX_TARGETS", cap)
    plan = bugfix_red_green_mod._OverlayPlan()
    _, targets, _ = plan_changed_tests(repo, base, head, repo, [], plan)
    assert path in targets
    if other == "tests/test_other.py":
        assert other in targets
    assert not plan.modules
    assert any(reason in note for note in plan.notes)


def test_2290_fixture_repo_rejects_green_to_green_test(tmp_path: Path) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_weak_zero_again():\n"
                "    assert add(7, 0) == 7\n"
            ),
        },
    )
    head = _commit(repo, "fix add but add weak test")

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[124],
    )
    assert verdict.passed is False
    assert verdict.classification == "green-green"
    assert "#124" in verdict.summary
    assert _worktree_count(repo) == 1


def test_2290_fixture_repo_fails_without_tests(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
        },
    )
    no_test_head = _commit(repo, "fix without test")
    no_test = verify_red_green(
        repo=repo,
        base=base,
        head=no_test_head,
        python_executable=sys.executable,
        bug_issues=[125],
    )
    assert (no_test.outcome, no_test.classification) == ("fail", "no-tests")
    assert not no_test.passed


def test_2290_fixture_repo_fails_broken_head(tmp_path: Path) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "tests/test_broken.py": ("def test_always_fails():\n    assert False\n"),
        },
    )
    broken_head = _commit(repo, "add broken test")
    broken = verify_red_green(
        repo=repo,
        base=base,
        head=broken_head,
        python_executable=sys.executable,
        bug_issues=[125],
    )
    assert broken.passed is False
    assert broken.classification == "head-failed"


def test_2290_fixture_repo_test_only_diff_does_not_bypass_red_green(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(9, 0) == 9\n"
            ),
            "docs/flake.md": "Pinned the flaky input.\n",
        },
    )
    head = _commit(repo, "fix a flaky test")
    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[129],
    )
    assert (verdict.outcome, verdict.classification) == (
        "fail",
        "green-green",
    )


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            "def test_mul():\n    from demo.calc import mul\n    assert mul(3, 4) == 12\n",
            id="test-body-import-error",
        ),
        pytest.param(
            "import pytest\n\n"
            "@pytest.fixture\ndef mul():\n    from demo.new import mul\n    return mul\n\n"
            "def test_mul(mul):\n    assert mul(3, 4) == 12\n",
            id="fixture-setup-module-not-found",
        ),
    ],
)
def test_2290_fixture_repo_rejects_parent_import_errors_after_collection(
    tmp_path: Path,
    source: str,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    mul = "def mul(a, b):\n    return a * b\n"
    _write_files(
        repo,
        {
            "src/demo/calc.py": (repo / "src/demo/calc.py").read_text(encoding="utf-8")
            + "\n"
            + mul,
            "src/demo/new.py": mul,
            "tests/test_mul.py": source,
        },
    )
    head = _commit(repo, "add symbols needed by the new test")
    verdict = verify_red_green(
        repo=repo, base=base, head=head, python_executable=sys.executable
    )
    assert (verdict.outcome, verdict.classification) == ("fail", "red-green-collection")


def test_2290_fixture_repo_rejects_import_error_on_parent_and_accepts_helper_overlay(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n"
                "\n"
                "def mul(a: int, b: int) -> int:\n"
                "    return a * b\n"
            ),
            "tests/test_mul.py": (
                "from demo.calc import mul\n"
                "\n"
                "def test_mul():\n"
                "    assert mul(3, 4) == 12\n"
            ),
        },
    )
    import_head = _commit(repo, "add new symbol tested by new file")

    repo2, base2 = _make_fixture_repo(tmp_path / "overlay")
    _write_files(
        repo2,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/calc_helpers.py": "EXPECTED_SUM = 5\n",
            "tests/test_calc_overlay.py": (
                "from calc_helpers import EXPECTED_SUM\n"
                "from demo.calc import add\n"
                "\n"
                "def test_add_with_helper():\n"
                "    assert add(2, 3) == EXPECTED_SUM\n"
            ),
        },
    )
    overlay_head = _commit(repo2, "add test helper and test")
    with ThreadPoolExecutor(max_workers=2) as pool:
        import_fut = pool.submit(
            verify_red_green,
            repo=repo,
            base=base,
            head=import_head,
            python_executable=sys.executable,
            bug_issues=[126],
        )
        overlay_fut = pool.submit(
            verify_red_green,
            repo=repo2,
            base=base2,
            head=overlay_head,
            python_executable=sys.executable,
            bug_issues=[127],
        )
        import_verdict = import_fut.result()
        overlay_verdict = overlay_fut.result()
    assert not import_verdict.passed
    assert import_verdict.classification == "red-green-collection"
    assert "no assertion ran" in import_verdict.summary
    assert overlay_verdict.passed is True, overlay_verdict.summary
    assert overlay_verdict.classification == "red-green", overlay_verdict.summary


_MUL = "\ndef mul(a: int, b: int) -> int:\n    return a * b\n"
_FIXED_ADD = "def add(a: int, b: int) -> int:\n    return a + b\n"
_NEW_NAME_TEST = "\ndef test_mul():\n    assert mul(3, 4) == 12\n"


def test_3047_fixture_repo_runs_tests_that_do_not_use_a_missing_import(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": _FIXED_ADD + _MUL,
            "tests/test_new_calc.py": (
                "from demo.calc import (\n    add,\n    mul,\n)\n"
                "from demo.calc import mul as product\n"
                + _NEW_NAME_TEST
                + "\ndef test_product():\n    assert product(3, 4) == 12\n"
                "\ndef test_sum():\n    assert add(2, 3) == 5\n"
                "\nclass TestAdd:\n"
                "    def test_zero(self):\n        assert add(0, 0) == 0\n"
                "    def test_negative(self):\n        assert add(1, -1) == 0\n"
            ),
        },
    )
    head = _commit(repo, "fix add, add mul and test both in one module")

    verdict = verify_red_green(
        repo=repo, base=base, head=head, python_executable=sys.executable
    )

    assert verdict.classification == "red-green", verdict.summary
    assert verdict.red_tests == (
        "tests.test_new_calc::test_sum",
        "tests.test_new_calc.TestAdd::test_negative",
    )
    assert "tests/test_new_calc.py: mul" in verdict.summary


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            "from demo.calc import add, mul\n"
            + _NEW_NAME_TEST
            + "\ndef test_zero():\n    assert add(5, 0) == 5\n",
            id="independent-test-is-green-on-the-parent",
        ),
        pytest.param(
            "from demo.calc import mul\n\n"
            "def test_mul():\n"
            "    try:\n        result = mul(3, 4)\n"
            "    except Exception:\n        result = None\n"
            "    assert result == 12\n",
            id="test-swallows-the-missing-name",
        ),
        pytest.param(
            "import pytest\nfrom demo.calc import mul\n\n"
            "@pytest.fixture\ndef product():\n"
            "    return mul(3, 4) if 'mul' in globals() else None\n\n"
            "def test_mul(product):\n    assert product == 12\n",
            id="fixture-uses-the-missing-name",
        ),
        pytest.param(
            "import demo.calc\nfrom demo.calc import mul\n\n"
            "def test_attribute():\n    assert demo.calc.mul(3, 4) == 12\n\n"
            "def test_string():\n    assert hasattr(demo.calc, 'mul')\n",
            id="tests-mention-the-missing-name",
        ),
        pytest.param(
            "import demo\nfrom demo.new import mul\n\n"
            "def test_module():\n    assert hasattr(demo, 'new')\n",
            id="test-mentions-the-missing-module",
        ),
        pytest.param(
            "import pytest\nfrom demo.calc import add, mul\n\n"
            "@pytest.fixture(autouse=True)\ndef setup():\n    mul(1, 1)\n\n"
            "def test_sum():\n    assert add(2, 3) == 5\n",
            id="autouse-fixture-uses-the-missing-name",
        ),
        pytest.param(
            "from demo.calc import add, mul\n\nTWELVE = mul(3, 4)\n\n"
            "def test_sum():\n    assert add(2, 3) == 5\n",
            id="module-code-uses-the-missing-name",
        ),
        pytest.param(
            "from demo.calc import mul as prod\n\n"
            "def test_product():\n    assert prod(3, 4) == 12\n\n"
            "def test_suite():\n    test_product()\n",
            id="test-calls-a-test-that-uses-the-missing-name",
        ),
        pytest.param(
            "from demo.calc import mul as prod\n\n"
            "class TestProduct:\n"
            "    def test_product(self):\n        assert prod(3, 4) == 12\n\n"
            "    def test_suite(self):\n        self.test_product()\n\n"
            "class TestInherited(TestProduct):\n"
            "    def test_again(self):\n        self.test_product()\n\n"
            "def test_instance():\n    TestProduct().test_product()\n",
            id="method-calls-a-method-that-uses-the-missing-name",
        ),
        pytest.param(
            "import sys\nfrom demo.calc import mul as prod\n\n"
            "def test_product():\n    assert prod(3, 4) == 12\n\n"
            "def test_lookup():\n"
            "    getattr(sys.modules[__name__], 'test_' + 'product')()\n",
            id="test-looks-up-a-user-of-the-missing-name",
        ),
        pytest.param(
            "from demo.calc import add, mul\n\nRESULTS = []\n\n"
            "def test_mul():\n    RESULTS.append(mul(3, 4))\n\n"
            "def test_results():\n    assert RESULTS and add(5, 0) == 5\n",
            id="test-needs-state-from-a-test-that-cannot-run",
        ),
        pytest.param(
            "import pytest\nfrom demo.calc import add, mul\n\n"
            "@pytest.fixture\ndef total():\n"
            "    value = add(2, 3)\n    assert value == 5\n    return value\n\n"
            "def test_sum(total):\n    assert total\n",
            id="independent-fixture-setup-fails",
        ),
    ],
)
def test_3047_fixture_repo_missing_import_never_supplies_red(
    tmp_path: Path, source: str
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": _FIXED_ADD + _MUL,
            "src/demo/new.py": _MUL,
            "tests/test_mul.py": source,
        },
    )
    head = _commit(repo, "add mul without a test that reproduces a bug")

    verdict = verify_red_green(
        repo=repo, base=base, head=head, python_executable=sys.executable
    )

    assert (verdict.outcome, verdict.classification) == ("fail", "red-green-collection")


_STAGED_TEST = (
    "import subprocess\nimport sys\n\n"
    "from demo.calc import add\n\n"
    "def test_staged_scripts(tmp_path):\n"
    "    staged = tmp_path / 'scripts'\n"
    "    staged.mkdir()\n"
    "    (staged / '__init__.py').touch()\n"
    "    (staged / 'origin.py').write_text('NAME = 2')\n"
    "    (staged / 'run.py').write_text(\n"
    "        'import sys; sys.path.append(sys.argv[1])\\n'\n"
    "        'from scripts.origin import NAME; print(NAME)'\n"
    "    )\n"
    "    output = subprocess.check_output(\n"
    "        [sys.executable, str(staged / 'run.py'), str(tmp_path)], text=True\n"
    "    )\n"
    "    assert (output.strip(), add(2, 3)) == ('2', 5)\n"
)


def test_3047_fixture_repo_head_failure_blocks_even_if_another_run_passes(
    tmp_path: Path,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    red = "\ndef test_sum():\n    assert add(2, 3) == 5\n"
    _write_files(repo, {"scripts/__init__.py": "", "scripts/origin.py": "NAME = 1\n"})
    base = _commit(repo, "repository scripts")
    fixed = {"src/demo/calc.py": _FIXED_ADD}
    # Fails only while the repository root is on PYTHONPATH.
    _write_files(repo, {**fixed, "tests/test_staged.py": _STAGED_TEST + red})
    staged = _commit(repo, "fix add and test a staged checkout")
    subprocess.run(["git", "checkout", "-q", base], cwd=repo, check=True)
    # Fails only after another selected module.
    _write_files(
        repo,
        {
            **fixed,
            "tests/test_a_leak.py": (
                "import demo.calc\n\ndef test_leak():\n    demo.calc.LEAKED = True\n"
            ),
            "tests/test_b_victim.py": (
                "import demo.calc\nfrom demo.calc import add\n\n"
                "def test_clean():\n    assert not hasattr(demo.calc, 'LEAKED')\n" + red
            ),
        },
    )
    contaminated = _commit(repo, "fix add but leak state between modules")

    for head in (staged, contaminated):
        verdict = verify_red_green(
            repo=repo, base=base, head=head, python_executable=sys.executable
        )
        assert verdict.classification == "head-failed", verdict.summary


def test_3047_fixture_repo_uncommitted_overlay_never_supplies_red(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": _FIXED_ADD,
            "tests/test_calc.py": None,
            "tests/test_checkout.py": (
                "import subprocess\n\n"
                "def test_checkout_matches_its_commit():\n"
                "    status = subprocess.check_output(\n"
                "        ['git', 'status', '--porcelain', '--', 'tests'], text=True\n"
                "    )\n"
                "    assert status == ''\n"
            ),
        },
    )
    head = _commit(repo, "fix add but only test the checkout")

    verdict = verify_red_green(
        repo=repo, base=base, head=head, python_executable=sys.executable
    )

    assert (verdict.outcome, verdict.classification) == ("fail", "green-green")


def test_3047_plan_keeps_the_module_when_a_shared_fixture_reads_it(
    tmp_path: Path,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    path = "tests/test_shared.py"
    module = (
        "from demo.calc import add\n\nVALUE = 0\n\n"
        "def test_visible():\n    assert VALUE >= 0\n\n"
        "def test_hidden(expected):\n    assert add(5, expected) == 5 + expected\n\n"
        "def test_other():\n    assert True\n"
    )
    _write_files(
        repo,
        {
            "tests/conftest.py": (
                "import pytest\n\n@pytest.fixture\n"
                "def expected(request):\n    return request.module.VALUE\n"
            ),
            path: module,
        },
    )
    base = _commit(repo, "a shared fixture reads the test module")
    _write_files(
        repo,
        {
            "src/demo/calc.py": _FIXED_ADD,
            path: module.replace("VALUE = 0", "VALUE = 3"),
        },
    )
    head = _commit(repo, "fix add and strengthen the shared value")

    verdict = verify_red_green(
        repo=repo, base=base, head=head, python_executable=sys.executable
    )

    assert verdict.targets == (path,)
    assert verdict.red_tests == ("tests.test_shared::test_hidden",)


def test_3047_plan_runs_only_tests_that_use_a_changed_helper(tmp_path: Path) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    module = (
        "import pytest\n"
        "from demo.calc import add\n"
        "\n"
        "CASES = [(5, 0, 5)]\n"
        "\n"
        "def _check(case):\n"
        "    a, b, total = case\n"
        "    assert add(a, b) == total\n"
        "\n"
        "@pytest.fixture\n"
        "def checked():\n"
        "    _check((7, 0, 7))\n"
        "\n"
        "def test_cases():\n"
        "    _check(CASES[-1])\n"
        "\n"
        "def test_fixture(checked):\n"
        "    assert True\n"
        "\n"
        "def test_unrelated():\n"
        "    assert add(9, 0) == 9\n"
    )
    _write_files(repo, {"tests/test_calc_cases.py": module})
    base = _commit(repo, "tests with a shared helper")
    _write_files(
        repo,
        {
            "src/demo/calc.py": _FIXED_ADD,
            "tests/test_calc_cases.py": module.replace(
                "CASES = [(5, 0, 5)]", "CASES = [(5, 0, 5), (2, 3, 5)]"
            ),
        },
    )
    constant_head = _commit(repo, "fix add and extend the shared cases")
    _write_files(
        repo,
        {
            "tests/test_calc_cases.py": module.replace(
                "    a, b, total = case\n", "    a, b, total = case\n    a, b = b, a\n"
            )
        },
    )
    helper_head = _commit(repo, "swap the operands in the shared helper")

    path = "tests/test_calc_cases.py"
    _, constant_targets, _ = plan_changed_tests(repo, base, constant_head, repo, [])
    _, helper_targets, _ = plan_changed_tests(repo, base, helper_head, repo, [])
    verdict = verify_red_green(
        repo=repo, base=base, head=constant_head, python_executable=sys.executable
    )

    assert constant_targets == [f"{path}::test_cases"]
    assert helper_targets == [f"{path}::test_cases", f"{path}::test_fixture"]
    assert verdict.red_tests == ("tests.test_calc_cases::test_cases",)


def test_2290_fixture_repo_unions_helper_consumers_with_changed_tests(
    tmp_path: Path,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "tests/calc_cases.py": "CASES = [(5, 0, 5)]\n",
            "tests/test_calc_cases.py": (
                "from calc_cases import CASES\n"
                "from demo.calc import add\n"
                "\n"
                "def test_cases():\n"
                "    for a, b, total in CASES:\n"
                "        assert add(a, b) == total\n"
            ),
        },
    )
    base = _commit(repo, "shared cases miss the bug")
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/calc_cases.py": "CASES = [(5, 0, 5), (2, 3, 5)]\n",
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "    assert add(7, 0) == 7\n"
            ),
        },
    )
    head = _commit(repo, "fix add, strengthen shared cases, touch another test")
    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[132],
    )
    assert verdict.targets == (
        "tests/test_calc.py::test_zero_identity",
        "tests/test_calc_cases.py",
    ), verdict.summary
    assert verdict.classification == "red-green", verdict.summary
    assert any("test_cases" in item for item in verdict.red_tests), verdict.summary


def test_2290_fixture_repo_prefers_assertion_red_over_collection_error(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n"
                "\n"
                "def mul(a: int, b: int) -> int:\n"
                "    return a * b\n"
            ),
            "tests/test_a_mul.py": (
                "from demo.calc import mul\n"
                "\n"
                "def test_mul():\n"
                "    assert mul(3, 4) == 12\n"
            ),
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_positive_sum():\n"
                "    assert add(2, 3) == 5\n"
            ),
        },
    )
    head = _commit(repo, "fix add, add mul and tests")
    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[130],
    )
    assert verdict.classification == "red-green", verdict.summary
    assert any("test_positive_sum" in item for item in verdict.red_tests), (
        verdict.summary
    )


def test_2290_fixture_repo_parent_conftest_crash_is_parent_error(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n"
                "\n"
                "def mul(a: int, b: int) -> int:\n"
                "    return a * b\n"
            ),
            "tests/conftest.py": (
                "import pytest\n"
                "\n"
                "from demo.calc import mul\n"
                "\n"
                "@pytest.fixture\n"
                "def product():\n"
                "    return mul\n"
            ),
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_product(product):\n"
                "    assert product(3, 4) == 12\n"
            ),
        },
    )
    head = _commit(repo, "conftest imports a name the fix adds")
    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[131],
    )
    assert (verdict.outcome, verdict.classification) == ("fail", "parent-error")
    assert "also passed" not in verdict.summary
    assert "ImportError" in verdict.summary or "mul" in verdict.summary


def test_2290_fixture_repo_skipped_tests_on_runner_fail(
    tmp_path: Path,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/test_skipped.py": (
                "import pytest\n"
                "\n"
                "@pytest.mark.skip(reason='wrong platform')\n"
                "def test_only_skipped():\n"
                "    assert True\n"
            ),
        },
    )
    head = _commit(repo, "add skipped-only test")
    repo_partly, base_partly = _make_fixture_repo(tmp_path / "partly")
    _write_files(
        repo_partly,
        {
            "src/demo/calc.py": ("def add(a: int, b: int) -> int:\n    return a + b\n"),
            "tests/test_skipped.py": (
                "import pytest\n"
                "\n"
                "@pytest.mark.skip(reason='wrong platform')\n"
                "def test_only_skipped():\n"
                "    assert True\n"
            ),
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_zero_again():\n"
                "    assert add(7, 0) == 7\n"
            ),
        },
    )
    partly_head = _commit(repo_partly, "add a test that runs here")
    with ThreadPoolExecutor(max_workers=2) as pool:
        verdict_fut = pool.submit(
            verify_red_green,
            repo=repo,
            base=base,
            head=head,
            python_executable=sys.executable,
            bug_issues=[128],
        )
        partly_fut = pool.submit(
            verify_red_green,
            repo=repo_partly,
            base=base_partly,
            head=partly_head,
            python_executable=sys.executable,
            bug_issues=[128],
        )
        verdict = verdict_fut.result()
        partly = partly_fut.result()
    assert (verdict.outcome, verdict.classification) == ("fail", "no-head-passes")
    assert (partly.outcome, partly.classification) == (
        "fail",
        "green-green-skipped",
    )


def test_2290_fixture_repo_parallel_multi_file_red_green_and_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _k in (
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_XDIST_TESTRUNUID",
    ):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)

    # Subcase A: 5 distinct files with 1 collection error + 1 assertion red -> red-green via xdist.
    repo, base = _make_fixture_repo(tmp_path / "mixed")
    files_mixed: dict[str, str | None] = {
        "src/demo/calc.py": (
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
            "\n"
            "def mul(a: int, b: int) -> int:\n"
            "    return a * b\n"
        ),
        "tests/test_m0_import.py": (
            "import os\n"
            "from demo.calc import mul\n"
            "\n"
            "def test_mul_parallel():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            "    assert mul(3, 4) == 12\n"
        ),
        "tests/test_m1_red.py": (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            "def test_positive_sum_parallel():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            "    assert add(2, 3) == 5\n"
        ),
    }
    for idx in range(2, 5):
        files_mixed[f"tests/test_m{idx}_ok.py"] = (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            f"def test_zero_{idx}():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            f"    assert add({idx + 5}, 0) == {idx + 5}\n"
        )
    _write_files(repo, files_mixed)
    head_mixed = _commit(repo, "fix add, add mul, and add 5 test files")

    # Subcase B: 4 distinct files where only collection/import errors fail on parent -> red-green-collection.
    repo_col, base_col = _make_fixture_repo(tmp_path / "collection")
    files_col: dict[str, str | None] = {
        "src/demo/calc.py": (
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
            "\n"
            "def mul(a: int, b: int) -> int:\n"
            "    return a * b\n"
        ),
        "tests/test_c0_import.py": (
            "import os\n"
            "from demo.calc import mul\n"
            "\n"
            "def test_mul_only():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            "    assert mul(3, 4) == 12\n"
        ),
    }
    for idx in range(1, 4):
        files_col[f"tests/test_c{idx}_ok.py"] = (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            f"def test_zero_{idx}():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            f"    assert add({idx + 2}, 0) == {idx + 2}\n"
        )
    _write_files(repo_col, files_col)
    head_col = _commit(repo_col, "add mul with 4 test files and no assertion red")
    with ThreadPoolExecutor(max_workers=2) as pool:
        mixed_fut = pool.submit(
            verify_red_green,
            repo=repo,
            base=base,
            head=head_mixed,
            python_executable=sys.executable,
            bug_issues=[2290],
        )
        col_fut = pool.submit(
            verify_red_green,
            repo=repo_col,
            base=base_col,
            head=head_col,
            python_executable=sys.executable,
            bug_issues=[2290],
        )
        mixed_verdict = mixed_fut.result()
        col_verdict = col_fut.result()
    assert mixed_verdict.passed is True, mixed_verdict.summary
    assert mixed_verdict.classification == "red-green", mixed_verdict.summary
    assert mixed_verdict.red_tests == ("tests.test_m1_red::test_positive_sum_parallel",)
    assert _worktree_count(repo) == 1
    assert col_verdict.passed is False, col_verdict.summary
    assert col_verdict.classification == "red-green-collection", col_verdict.summary
    assert "no assertion ran" in col_verdict.summary
    assert _worktree_count(repo_col) == 1


def test_2290_fixture_repo_parallel_falls_back_to_serial_without_xdist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    for _k in (
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_XDIST_TESTRUNUID",
    ):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    orig_import_module = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, package=None: (
            (_ for _ in ()).throw(ModuleNotFoundError(f"No module named '{name}'"))
            if name in {"xdist", "xdist.plugin", "xdist.newhooks", "execnet"}
            else orig_import_module(name, package)
        ),
    )

    repo, base = _make_fixture_repo(tmp_path)
    files: dict[str, str | None] = {
        "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        "tests/test_s0_red.py": (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            "def test_positive_sum_serial():\n"
            "    assert 'PYTEST_XDIST_WORKER' not in os.environ\n"
            "    assert add(2, 3) == 5\n"
        ),
    }
    for idx in range(1, 4):
        files[f"tests/test_s{idx}_ok.py"] = (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            f"def test_zero_{idx}():\n"
            "    assert 'PYTEST_XDIST_WORKER' not in os.environ\n"
            f"    assert add({idx + 1}, 0) == {idx + 1}\n"
        )
    _write_files(repo, files)
    head = _commit(repo, "fix add across 4 files without xdist")

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[2290],
    )
    assert verdict.passed is True, verdict.summary
    assert verdict.classification == "red-green", verdict.summary
    assert verdict.red_tests == ("tests.test_s0_red::test_positive_sum_serial",)
    assert _worktree_count(repo) == 1


def test_2290_fixture_repo_parallel_crashed_parent_worker_is_parent_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _k in (
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_XDIST_TESTRUNUID",
    ):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)

    repo, _ = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "src/demo/calc.py": (
                "CRASH_ON_PARENT = True\n"
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n"
            ),
        },
    )
    base = _commit(repo, "parent where worker crashes mid-test")
    files: dict[str, str | None] = {
        "src/demo/calc.py": (
            "CRASH_ON_PARENT = False\n"
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        ),
        "tests/test_crash0.py": (
            "import os\n"
            "from demo.calc import CRASH_ON_PARENT\n"
            "\n"
            "def test_worker_crash():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            "    if CRASH_ON_PARENT:\n"
            "        os._exit(137)\n"
        ),
    }
    for idx in range(1, 4):
        files[f"tests/test_crash_ok{idx}.py"] = (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            f"def test_ok_{idx}():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            f"    assert add({idx}, 0) == {idx}\n"
        )
    _write_files(repo, files)
    head = _commit(repo, "avoid worker crash on head across 4 files")

    # Mixed result: parent worker crash alongside a genuine failing sibling STILL returns parent-error.
    repo_mix, _ = _make_fixture_repo(tmp_path / "mixed-crash")
    _write_files(
        repo_mix,
        {
            "src/demo/calc.py": (
                "CRASH_ON_PARENT = True\n"
                "def add(a: int, b: int) -> int:\n"
                "    return a - b\n"
            ),
        },
    )
    base_mix = _commit(repo_mix, "parent with both worker crash and add bug")
    files_mix: dict[str, str | None] = {
        "src/demo/calc.py": (
            "CRASH_ON_PARENT = False\n"
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        ),
        "tests/test_crash0.py": (
            "import os\n"
            "from demo.calc import CRASH_ON_PARENT\n"
            "\n"
            "def test_worker_crash():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            "    if CRASH_ON_PARENT:\n"
            "        os._exit(137)\n"
        ),
        "tests/test_crash_red1.py": (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            "def test_failing_sibling():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            "    assert add(2, 3) == 5\n"
        ),
    }
    for idx in range(2, 4):
        files_mix[f"tests/test_crash_ok{idx}.py"] = (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            f"def test_ok_{idx}():\n"
            "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
            f"    assert add({idx}, 0) == {idx}\n"
        )
    _write_files(repo_mix, files_mix)
    head_mix = _commit(repo_mix, "fix add and worker crash across 4 files")

    with ThreadPoolExecutor(max_workers=2) as pool:
        verdict_fut = pool.submit(
            verify_red_green,
            repo=repo,
            base=base,
            head=head,
            python_executable=sys.executable,
            bug_issues=[2290],
        )
        mixed_fut = pool.submit(
            verify_red_green,
            repo=repo_mix,
            base=base_mix,
            head=head_mix,
            python_executable=sys.executable,
            bug_issues=[2290],
        )
        verdict = verdict_fut.result()
        mixed_verdict = mixed_fut.result()
    assert verdict.passed is False, verdict.summary
    assert verdict.classification == "parent-error", verdict.summary
    assert verdict.red_tests == ()
    assert _worktree_count(repo) == 1
    assert mixed_verdict.passed is False, mixed_verdict.summary
    assert mixed_verdict.classification == "parent-error", mixed_verdict.summary
    assert mixed_verdict.red_tests == ()
    assert _worktree_count(repo_mix) == 1


def test_2290_fixture_repo_parallel_respects_pytest_addopts_and_repo_addopts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _k in (
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_XDIST_TESTRUNUID",
    ):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)

    def build_serial_assert_files() -> dict[str, str | None]:
        files: dict[str, str | None] = {
            "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_a0_red.py": (
                "import os\n"
                "from demo.calc import add\n"
                "\n"
                "def test_positive_sum_opt():\n"
                "    assert 'PYTEST_XDIST_WORKER' not in os.environ\n"
                "    assert add(2, 3) == 5\n"
            ),
        }
        for idx in range(1, 4):
            files[f"tests/test_a{idx}_ok.py"] = (
                "import os\n"
                "from demo.calc import add\n"
                "\n"
                f"def test_zero_{idx}():\n"
                "    assert 'PYTEST_XDIST_WORKER' not in os.environ\n"
                f"    assert add({idx + 1}, 0) == {idx + 1}\n"
            )
        return files

    # Case 1: PYTEST_ADDOPTS=-n0 disables auto-xdist and runs serially.
    repo_env, base_env = _make_fixture_repo(tmp_path / "env-addopts")
    _write_files(repo_env, build_serial_assert_files())
    head_env = _commit(repo_env, "fix add across 4 files with PYTEST_ADDOPTS")
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-n0")
    verdict_env = verify_red_green(
        repo=repo_env,
        base=base_env,
        head=head_env,
        python_executable=sys.executable,
        bug_issues=[2290],
    )
    assert verdict_env.passed is True, verdict_env.summary
    assert verdict_env.classification == "red-green", verdict_env.summary
    assert verdict_env.red_tests == ("tests.test_a0_red::test_positive_sum_opt",)
    assert _worktree_count(repo_env) == 1
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")

    # Case 2: pyproject.toml addopts = "-p no:xdist" disables auto-xdist and runs serially.
    repo_cfg, _ = _make_fixture_repo(tmp_path / "repo-addopts")
    _write_files(
        repo_cfg,
        {
            "pyproject.toml": ('[tool.pytest.ini_options]\naddopts = "-p no:xdist"\n'),
        },
    )
    base_cfg = _commit(repo_cfg, "repo disables xdist in pyproject.toml")
    _write_files(repo_cfg, build_serial_assert_files())
    head_cfg = _commit(repo_cfg, "fix add across 4 files with repo addopts")
    verdict_cfg = verify_red_green(
        repo=repo_cfg,
        base=base_cfg,
        head=head_cfg,
        python_executable=sys.executable,
        bug_issues=[2290],
    )
    assert verdict_cfg.passed is True, verdict_cfg.summary
    assert verdict_cfg.classification == "red-green", verdict_cfg.summary
    assert verdict_cfg.red_tests == ("tests.test_a0_red::test_positive_sum_opt",)
    assert _worktree_count(repo_cfg) == 1

    # Case 3: PYTEST_ADDOPTS="-c ci/pytest.ini" conservatively skips auto-xdist.
    repo_custom, _ = _make_fixture_repo(tmp_path / "custom-config")
    _write_files(
        repo_custom,
        {"ci/pytest.ini": "[pytest]\naddopts = -p no:xdist\n"},
    )
    base_custom = _commit(repo_custom, "repo with explicit ci/pytest.ini")
    _write_files(repo_custom, build_serial_assert_files())
    head_custom = _commit(repo_custom, "fix add across 4 files with -c ci/pytest.ini")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-c ci/pytest.ini")
    verdict_custom = verify_red_green(
        repo=repo_custom,
        base=base_custom,
        head=head_custom,
        python_executable=sys.executable,
        bug_issues=[2290],
    )
    assert verdict_custom.passed is True, verdict_custom.summary
    assert verdict_custom.classification == "red-green", verdict_custom.summary
    assert verdict_custom.red_tests == ("tests.test_a0_red::test_positive_sum_opt",)
    assert _worktree_count(repo_custom) == 1
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)


def test_2290_fixture_repo_parallel_broken_xdist_autoload_falls_back_with_no_xdist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _k in (
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_XDIST_TESTRUNUID",
    ):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)

    # A broken execnet on child PYTHONPATH crashes pytest11 xdist autoload unless -p no:xdist is passed.
    repo, _ = _make_fixture_repo(tmp_path / "broken-autoload")
    _write_files(
        repo,
        {
            "src/execnet.py": "raise RuntimeError('broken execnet in child')\n",
        },
    )
    base = _commit(repo, "parent with broken execnet shadowing xdist autoload")
    files: dict[str, str | None] = {
        "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        "tests/test_bx0_red.py": (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            "def test_positive_sum_recovered():\n"
            "    assert 'PYTEST_XDIST_WORKER' not in os.environ\n"
            "    assert add(2, 3) == 5\n"
        ),
    }
    for idx in range(1, 4):
        files[f"tests/test_bx{idx}_ok.py"] = (
            "import os\n"
            "from demo.calc import add\n"
            "\n"
            f"def test_zero_{idx}():\n"
            "    assert 'PYTEST_XDIST_WORKER' not in os.environ\n"
            f"    assert add({idx + 1}, 0) == {idx + 1}\n"
        )
    _write_files(repo, files)
    head = _commit(repo, "fix add across 4 files with broken child xdist autoload")

    # Path A: startup-error serial fallback disables xdist autoload with -p no:xdist.
    verdict_startup = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[2290],
    )
    assert verdict_startup.passed is True, verdict_startup.summary
    assert verdict_startup.classification == "red-green", verdict_startup.summary
    assert verdict_startup.red_tests == (
        "tests.test_bx0_red::test_positive_sum_recovered",
    )
    assert _worktree_count(repo) == 1

    # Path B: failed _python_has_xdist probe ALSO disables xdist autoload with -p no:xdist.
    import importlib

    orig_import_module = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, package=None: (
            (_ for _ in ()).throw(ModuleNotFoundError(f"No module named '{name}'"))
            if name == "execnet"
            else orig_import_module(name, package)
        ),
    )
    verdict_probe = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[2290],
    )
    assert verdict_probe.passed is True, verdict_probe.summary
    assert verdict_probe.classification == "red-green", verdict_probe.summary
    assert verdict_probe.red_tests == (
        "tests.test_bx0_red::test_positive_sum_recovered",
    )
    assert _worktree_count(repo) == 1


def test_2290_fixture_repo_parallel_collection_mismatch_falls_back_to_serial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _k in (
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_XDIST_TESTRUNUID",
    ):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)

    repo, base = _make_fixture_repo(tmp_path)
    files: dict[str, str | None] = {
        "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        "tests/test_cm0_mismatch.py": (
            "import os\n"
            "import pytest\n"
            "\n"
            "_WORKER = os.environ.get('PYTEST_XDIST_WORKER', '')\n"
            "@pytest.mark.parametrize('x', [1] if _WORKER == 'gw0' else [1, 2])\n"
            "def test_worker_divergent_collection(x):\n"
            "    assert x > 0\n"
        ),
        "tests/test_cm1_red.py": (
            "from demo.calc import add\n"
            "\n"
            "def test_positive_sum_after_retry():\n"
            "    assert add(2, 3) == 5\n"
        ),
    }
    for idx in range(2, 4):
        files[f"tests/test_cm{idx}_ok.py"] = (
            "from demo.calc import add\n"
            "\n"
            f"def test_zero_{idx}():\n"
            f"    assert add({idx + 3}, 0) == {idx + 3}\n"
        )
    _write_files(repo, files)
    head = _commit(repo, "fix add alongside xdist-divergent collection module")

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[2290],
    )
    assert verdict.passed is True, verdict.summary
    assert verdict.classification == "red-green", verdict.summary
    assert verdict.red_tests == ("tests.test_cm1_red::test_positive_sum_after_retry",)
    assert _worktree_count(repo) == 1


def test_2290_cli_verify_and_classify_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _make_fixture_repo(tmp_path / "cli")
    _write_files(
        repo,
        {
            "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_calc.py": (
                "from demo.calc import add\n\n"
                "def test_zero_identity():\n    assert add(5, 0) == 5\n\n"
                "def test_sum():\n    assert add(1, 2) == 3\n"
            ),
        },
    )
    head = _commit(repo, "fix add")
    summary = tmp_path / "summary.md"
    rc = bugfix_main(
        [
            "verify",
            "--repo",
            str(repo),
            "--base",
            base,
            "--head",
            head,
            "--bug-issues",
            "[2290]",
            "--summary",
            str(summary),
        ]
    )
    assert rc == 0
    assert "Red->green verified" in summary.read_text(encoding="utf-8")

    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"pull_request": {"number": 42, "draft": False}}),
        encoding="utf-8",
    )
    output = tmp_path / "gh-output.txt"
    responses: dict[str, dict[str, Any]] = {
        f"repos/{REPO}/pulls/42": {
            "draft": False,
            "body": "Fixes #99",
            "labels": [],
        },
        f"repos/{REPO}/issues/99": {
            "labels": [{"name": "bug"}],
        },
    }
    monkeypatch.setattr(
        "scripts.ci_bugfix_policy._linked_closing_issues", lambda *_: []
    )
    monkeypatch.setattr(
        "scripts.ci_bugfix_policy.gh_api_json",
        lambda path, **_kwargs: responses.get(path),
    )
    assert (
        bugfix_main(
            [
                "classify",
                "--event",
                str(event),
                "--repository",
                REPO,
                "--output",
                str(output),
            ]
        )
        == 0
    )
    parsed = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    assert parsed["required"] == "true"
    assert parsed["status"] == "run"
    assert parsed["bug_issues"] == "[99]"

    preflight = [
        "preflight",
        "--repo",
        str(repo),
        "--base",
        base,
        "--head",
        head,
        "--bug-issues",
        parsed["bug_issues"],
    ]
    assert bugfix_main(preflight) == 0
    preflight[preflight.index("--head") + 1] = base
    assert bugfix_main(preflight + ["--summary", str(summary)]) == 1
    assert (
        "no test under tests/, gui/next/tests/, or gui/app/tests/ changed"
        in summary.read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("initial_body", ["Part of #99", "Fixes #99"])
def test_2290_final_classify_rejects_stale_bugfix_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_body: str
) -> None:
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {"pull_request": {"number": 42, "draft": False, "body": "Part of #99"}}
        ),
        encoding="utf-8",
    )
    pr = {"body": initial_body, "labels": [{"name": "no-regression-test"}]}
    responses = {
        f"repos/{REPO}/pulls/42": pr,
        f"repos/{REPO}/issues/99": {"labels": [{"name": "bug"}]},
        f"repos/{REPO}/issues/42/events": [
            [
                {
                    "event": "labeled",
                    "label": {"name": "no-regression-test"},
                    "actor": {"login": "theontho"},
                }
            ]
        ],
    }
    if initial_body == "Fixes #99":
        pr["body"] += "\nNo-regression-test: GUI-only fix"
    monkeypatch.setattr(
        "scripts.ci_bugfix_policy._linked_closing_issues", lambda *_: []
    )
    monkeypatch.setattr(
        "scripts.ci_bugfix_policy.gh_api_json", lambda path, **_kwargs: responses[path]
    )
    output = tmp_path / "outputs"
    classify = ["classify", "--event", str(event), "--repository", REPO]
    assert bugfix_main(classify + ["--output", str(output)]) == 0
    parsed = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    assert parsed["required"] == "false"
    gate = classify + ["--expect-policy", parsed["fingerprint"]]
    assert bugfix_main(gate) == 0
    pr.update(body="Fixes #99", labels=[])
    assert bugfix_main(gate) == 1


@LINUX_BASH
def test_2290_select_trusted_bugfix_policy_archives_parent_scripts(
    tmp_path: Path,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    script = "scripts/ci_bugfix_red_green.py"
    base_script = (ROOT / script).read_text(encoding="utf-8")
    _write_files(repo, {script: base_script})
    _commit(repo, "enable required base policy")
    _write_files(repo, {script: "# PR copy, not trusted\n"})
    _commit(repo, "change PR policy copy")
    runner_temp = tmp_path / "runner-temp"
    output = tmp_path / "outputs"
    subprocess.run(
        ["bash", "-c", workflow_shell("Select the trusted bugfix policy code")],
        cwd=repo,
        env={
            **os.environ,
            "QUEUE_BASE": "",
            "GITHUB_WORKSPACE": str(repo),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_OUTPUT": str(output),
        },
        check=True,
    )
    root = Path(output.read_text(encoding="utf-8").strip().removeprefix("root="))
    assert root.is_relative_to(runner_temp)
    assert (root / script).read_text(encoding="utf-8") == base_script


def test_2290_pr_ci_requires_bugfix_red_green_read_only() -> None:
    parsed = yaml.safe_load(
        (ROOT / ".github/workflows/pr_ci.yml").read_text(encoding="utf-8")
    )
    jobs = parsed["jobs"]
    changes = jobs["changes"]
    assert changes["permissions"]["issues"] == "read"
    assert changes["permissions"]["pull-requests"] == "read"
    classify = next(
        step for step in changes["steps"] if step.get("id") == "bugfix-check"
    )
    assert "continue-on-error" not in classify
    assert "flags+=(--queue)" in classify["run"]
    assert "if" not in classify

    replay = jobs["bugfix-red-green"]
    assert all(perm == "read" for perm in replay["permissions"].values())
    assert "github.event_name == 'pull_request'" in replay["if"]
    assert "github.event.pull_request.draft != true" in replay["if"]
    assert "needs.changes.outputs.bugfix_red_green == 'true'" in replay["if"]
    assert all("continue-on-error" not in step for step in replay["steps"])
    assert all("GH_TOKEN" not in step.get("env", {}) for step in replay["steps"])
    setup = {step.get("uses"): step for step in replay["steps"]}
    assert (
        setup["./.github/actions/setup-gui"]["if"]
        == "steps.bugfix-targets.outputs.gui == 'true'"
    )
    assert (
        setup["./.github/actions/setup-pixi"]["if"]
        == "steps.bugfix-targets.outputs.python != 'false' || steps.bugfix-targets.outputs.app == 'true'"
    )
    chromium = next(
        step for step in replay["steps"] if step.get("name") == "Restore Chromium"
    )
    assert chromium["if"] == "steps.bugfix-targets.outputs.browser == 'true'"
    for name in ("changes", "bugfix-red-green", "required"):
        root = next(
            step for step in jobs[name]["steps"] if step.get("id") == "bugfix-root"
        )
        assert 'git archive "$base" scripts' in root["run"]
    for gate in ("ready-gate", "required"):
        assert "bugfix-red-green" in jobs[gate]["needs"]
    recheck = jobs["required"]["steps"][-1]
    assert recheck["if"] == "github.event_name == 'pull_request'"
    assert '--expect-policy "$INITIAL_POLICY"' in recheck["run"]


def test_2666_mixed_pr_short_circuits_gui_after_python_proves_red_green(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    gui = "/".join(("gui", "next"))
    browser_test = f"{gui}/tests/feature.browser.mjs"
    _write_files(
        repo,
        {
            "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_positive_sum():\n"
                "    assert add(2, 3) == 5\n"
            ),
            browser_test: 'import { test } from "node:test";\ntest("smoke", () => {});\n',
        },
    )
    head = _commit(repo, "fix add with python regression and browser test")

    gui_calls: list[str] = []

    def record_prepare(_tree: Path, _targets: list[str]) -> None:
        gui_calls.append("prepare_gui")

    def record_cases(
        _tree: Path, _changes: list[ci_bugfix_gui.GuiTestDiff]
    ) -> dict[str, list[ci_bugfix_gui.GuiTestCase]]:
        gui_calls.append("changed_gui_cases")
        return {browser_test: [{"name": "smoke", "line": 2, "column": 1}]}

    def record_run(
        _tree: Path,
        side: str,
        _cases: dict[str, list[ci_bugfix_gui.GuiTestCase]],
        _timeout: float,
        *,
        deadline: float | None = None,
    ) -> list[ReplayRunResult]:
        gui_calls.append(f"run_gui_tests:{side}")
        return [
            ReplayRunResult(
                passed=frozenset({("tests/feature.browser.mjs.2:1", "smoke")}),
                failed=frozenset(),
                skipped=frozenset(),
                collection_errors=(),
                exit_code=0,
                timed_out=False,
            )
        ]

    monkeypatch.setattr("scripts.ci_bugfix_red_green.prepare_gui", record_prepare)
    monkeypatch.setattr("scripts.ci_bugfix_red_green.changed_gui_cases", record_cases)
    monkeypatch.setattr("scripts.ci_bugfix_red_green.run_gui_tests", record_run)

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[2666],
    )
    assert verdict.passed is True
    assert verdict.classification == "red-green"
    assert any("test_positive_sum" in item for item in verdict.red_tests)
    assert gui_calls == []
    assert _worktree_count(repo) == 1


def test_2666_mixed_pr_falls_through_to_gui_when_python_has_no_red(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    gui = "/".join(("gui", "next"))
    browser_test = f"{gui}/tests/feature.browser.mjs"
    _write_files(
        repo,
        {
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_weak_zero():\n"
                "    assert add(7, 0) == 7\n"
            ),
            browser_test: 'import { test } from "node:test";\ntest("regression", () => {});\n',
        },
    )
    head = _commit(repo, "touch python test without red and add gui regression")

    gui_sides: list[str] = []

    def fake_prepare(_tree: Path, _targets: list[str]) -> None:
        return None

    def fake_cases(
        _tree: Path, _changes: list[ci_bugfix_gui.GuiTestDiff]
    ) -> dict[str, list[ci_bugfix_gui.GuiTestCase]]:
        return {browser_test: [{"name": "regression", "line": 2, "column": 1}]}

    def fake_run(
        tree: Path,
        side: str,
        _cases: dict[str, list[ci_bugfix_gui.GuiTestCase]],
        _timeout: float,
        *,
        deadline: float | None = None,
    ) -> list[ReplayRunResult]:
        gui_sides.append(side)
        assert (tree / browser_test).is_file()
        key = ("tests/feature.browser.mjs.2:1", "regression")
        if side == "head":
            return [
                ReplayRunResult(
                    passed=frozenset({key}),
                    failed=frozenset(),
                    skipped=frozenset(),
                    collection_errors=(),
                    exit_code=0,
                    timed_out=False,
                )
            ]
        return [
            ReplayRunResult(
                passed=frozenset(),
                failed=frozenset({key}),
                skipped=frozenset(),
                collection_errors=(),
                exit_code=1,
                timed_out=False,
            )
        ]

    monkeypatch.setattr("scripts.ci_bugfix_red_green.prepare_gui", fake_prepare)
    monkeypatch.setattr("scripts.ci_bugfix_red_green.changed_gui_cases", fake_cases)
    monkeypatch.setattr("scripts.ci_bugfix_red_green.run_gui_tests", fake_run)

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[2666],
    )
    assert verdict.passed is True
    assert verdict.classification == "red-green"
    assert verdict.red_tests == ("tests/feature.browser.mjs.2:1::regression",)
    assert gui_sides == ["head", "parent"]
    assert _worktree_count(repo) == 1


def test_2666_mixed_pr_fails_closed_when_python_head_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    gui = "/".join(("gui", "next"))
    browser_test = f"{gui}/tests/feature.browser.mjs"
    _write_files(
        repo,
        {
            "tests/test_broken.py": "def test_always_fails():\n    assert False\n",
            browser_test: 'import { test } from "node:test";\ntest("regression", () => {});\n',
        },
    )
    head = _commit(repo, "broken python test alongside browser test")

    gui_calls: list[str] = []

    def record_prepare(_tree: Path, _targets: list[str]) -> None:
        gui_calls.append("prepare_gui")

    def record_cases(
        _tree: Path, _changes: list[ci_bugfix_gui.GuiTestDiff]
    ) -> dict[str, list[ci_bugfix_gui.GuiTestCase]]:
        gui_calls.append("changed_gui_cases")
        return {browser_test: [{"name": "regression", "line": 2, "column": 1}]}

    def record_run(
        _tree: Path,
        side: str,
        _cases: dict[str, list[ci_bugfix_gui.GuiTestCase]],
        _timeout: float,
        *,
        deadline: float | None = None,
    ) -> list[ReplayRunResult]:
        gui_calls.append(f"run_gui_tests:{side}")
        key = ("tests/feature.browser.mjs.2:1", "regression")
        return [
            ReplayRunResult(
                passed=frozenset({key}) if side == "head" else frozenset(),
                failed=frozenset() if side == "head" else frozenset({key}),
                skipped=frozenset(),
                collection_errors=(),
                exit_code=0 if side == "head" else 1,
                timed_out=False,
            )
        ]

    monkeypatch.setattr("scripts.ci_bugfix_red_green.prepare_gui", record_prepare)
    monkeypatch.setattr("scripts.ci_bugfix_red_green.changed_gui_cases", record_cases)
    monkeypatch.setattr("scripts.ci_bugfix_red_green.run_gui_tests", record_run)

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[2666],
    )
    assert verdict.passed is False
    assert verdict.classification == "head-failed"
    assert gui_calls == []
    assert _worktree_count(repo) == 1


def test_2666_gui_browser_timeout_scales_independently_and_honors_small_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base = _make_fixture_repo(tmp_path)
    gui = "/".join(("gui", "next"))
    browser_files = [f"{gui}/tests/suite_{index}.browser.mjs" for index in range(6)]
    _write_files(
        repo,
        {
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_weak_zero():\n"
                "    assert add(7, 0) == 7\n"
            ),
            **dict.fromkeys(
                browser_files,
                'import { test } from "node:test";\ntest("regression", () => {});\n',
            ),
        },
    )
    head = _commit(repo, "mixed PR with green python test and six browser suites")

    active_count = [3]
    recorded_python: list[float] = []
    recorded_gui: list[tuple[str, float, float | None]] = []

    def fake_run_pytest(
        _tree: Path,
        _targets: list[str],
        *,
        junit_path: Path,
        basetemp: Path,
        python_executable: str = sys.executable,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        extra_args: tuple[str, ...] = (),
        call_only: bool = False,
    ) -> ReplayRunResult:
        del junit_path, basetemp, python_executable, extra_args
        recorded_python.append(timeout)
        return ReplayRunResult(
            passed=frozenset({("tests.test_calc", "test_weak_zero")}),
            failed=frozenset(),
            skipped=frozenset(),
            collection_errors=(),
            exit_code=0,
            timed_out=False,
        )

    def fake_prepare(_tree: Path, _targets: list[str]) -> None:
        return None

    def fake_cases(
        _tree: Path, _changes: list[ci_bugfix_gui.GuiTestDiff]
    ) -> dict[str, list[ci_bugfix_gui.GuiTestCase]]:
        return {
            path: [{"name": "regression", "line": 2, "column": 1}]
            for path in browser_files[: active_count[0]]
        }

    def fake_run_gui(
        _tree: Path,
        side: str,
        _cases: dict[str, list[ci_bugfix_gui.GuiTestCase]],
        timeout: float,
        *,
        deadline: float | None = None,
    ) -> list[ReplayRunResult]:
        recorded_gui.append((side, timeout, deadline))
        key = ("tests/suite_0.browser.mjs.2:1", "regression")
        return [
            ReplayRunResult(
                passed=frozenset({key}) if side == "head" else frozenset(),
                failed=frozenset() if side == "head" else frozenset({key}),
                skipped=frozenset(),
                collection_errors=(),
                exit_code=0 if side == "head" else 1,
                timed_out=False,
            )
        ]

    monkeypatch.setattr("scripts.ci_bugfix_red_green.run_pytest", fake_run_pytest)
    monkeypatch.setattr("scripts.ci_bugfix_red_green.prepare_gui", fake_prepare)
    monkeypatch.setattr("scripts.ci_bugfix_red_green.changed_gui_cases", fake_cases)
    monkeypatch.setattr("scripts.ci_bugfix_red_green.run_gui_tests", fake_run_gui)

    for count, requested_timeout, expected_timeout in (
        (1, DEFAULT_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS),
        (3, DEFAULT_TIMEOUT_SECONDS, 270.0),
        (6, DEFAULT_TIMEOUT_SECONDS, 420.0),
        (6, 2.0, 2.0),
        (6, 0.5, 0.5),
    ):
        active_count[0] = count
        recorded_python.clear()
        recorded_gui.clear()
        verdict = verify_red_green(
            repo=repo,
            base=base,
            head=head,
            python_executable=sys.executable,
            timeout=requested_timeout,
            bug_issues=[2666],
        )
        assert verdict.passed is True
        assert recorded_python == [requested_timeout, requested_timeout]
        assert recorded_gui == [
            ("head", expected_timeout, None),
            ("parent", expected_timeout, None),
        ]
    assert _worktree_count(repo) == 1


def test_2709_run_pytest_isolates_ancestor_config_and_runner_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    # Mirror CI's --basetemp=out/pytest-tmp layout: an ancestor checkout with its
    # own pyproject.toml and shadowing sources sits above the fixture repo.
    outer = tmp_path / "outer-checkout"
    _write_files(
        outer,
        {
            "pyproject.toml": (
                "[tool.pytest.ini_options]\n"
                'pythonpath = [".", "src", "tests"]\n'
                'addopts = "--nonexistent-outer-pytest-flag"\n'
            ),
            "src/demo/__init__.py": "",
            "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a - b\n",
            "tests/calc_cases.py": "CASES = [(2, 3, 999)]\n",
        },
    )
    outer_pycache = outer / "leaked-pycache"
    repo, _ = _make_fixture_repo(outer / "out" / "pytest-tmp" / "popen-gw2")
    _write_files(
        repo,
        {
            "tests/calc_cases.py": "CASES = [(5, 0, 5)]\n",
            "tests/test_calc_cases.py": (
                "import os\n"
                "from pathlib import Path\n"
                "from calc_cases import CASES\n"
                "from demo.calc import add\n"
                "\n"
                "def test_cases():\n"
                "    for key in (\n"
                "        'PYTEST_ADDOPTS',\n"
                "        'PYTEST_XDIST_WORKER',\n"
                "        'COVERAGE_PROCESS_START',\n"
                "    ):\n"
                "        assert key not in os.environ, f'leaked {key}'\n"
                "    pycache = os.environ.get('PYTHONPYCACHEPREFIX', '')\n"
                "    assert pycache and 'leaked-pycache' not in pycache\n"
                "    assert Path(pycache).is_dir()\n"
                "    for a, b, total in CASES:\n"
                "        assert add(a, b) == total\n"
            ),
        },
    )
    base = _commit(repo, "shared cases miss the bug")
    _write_files(
        repo,
        {
            "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/calc_cases.py": "CASES = [(5, 0, 5), (2, 3, 5)]\n",
        },
    )
    head = _commit(repo, "fix add and strengthen shared cases")

    monkeypatch.setenv("PYTEST_ADDOPTS", "--nonexistent-env-pytest-flag")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    monkeypatch.setenv("COVERAGE_PROCESS_START", str(outer / "missing.ini"))
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(outer_pycache))

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[2709],
    )
    assert verdict.classification == "red-green", verdict.summary
    assert not (repo / ".pytest_cache").exists()
    assert not (repo / "src" / "demo" / "__pycache__").exists()
    assert not (repo / "tests" / "__pycache__").exists()


def test_2709_verify_red_green_ignores_stale_same_size_pyc_without_mutating_tree(
    tmp_path: Path,
) -> None:
    import py_compile

    repo, _ = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            ".gitignore": "__pycache__\n*.pyc\n",
            "src/demo/calc.py": "def add(a: int, b: int) -> int:\n    return a - b\n",
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
            ),
        },
    )
    base = _commit(repo, "base with bug and pycache gitignore")
    calc = repo / "src/demo/calc.py"
    stale_pyc = Path(
        py_compile.compile(
            str(calc),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
    )
    before_stat = calc.stat()
    fixed_source = "def add(a: int, b: int) -> int:\n    return a + b\n"
    _write_files(
        repo,
        {
            "src/demo/calc.py": fixed_source,
            "tests/test_calc.py": (
                "from demo.calc import add\n"
                "\n"
                "def test_zero_identity():\n"
                "    assert add(5, 0) == 5\n"
                "\n"
                "def test_positive_sum():\n"
                "    assert add(2, 3) == 5\n"
            ),
        },
    )
    assert calc.stat().st_size == before_stat.st_size
    os.utime(calc, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns))
    head = _commit(repo, "same-size same-second fix behind stale pyc")

    # A symlinked __pycache__ pointing outside the replay tree must never be traversed or deleted.
    sentinel_pyc: Path | None = None
    if sys.platform != "win32":
        external_cache = tmp_path / "external-pycache"
        external_cache.mkdir()
        sentinel_pyc = external_cache / "test_calc.cpython-313.pyc"
        sentinel_pyc.write_bytes(b"sentinel")
        (repo / "tests" / "__pycache__").symlink_to(
            external_cache, target_is_directory=True
        )
    # Keep `repo` clean so verify_red_green runs directly against `repo` (with its stale .pyc).
    assert (
        subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=repo, text=True, encoding="utf-8"
        ).strip()
        == ""
    )

    verdict = verify_red_green(
        repo=repo,
        base=base,
        head=head,
        python_executable=sys.executable,
        bug_issues=[2709],
    )
    assert verdict.classification == "red-green", verdict.summary
    assert any("test_positive_sum" in item for item in verdict.red_tests), (
        verdict.summary
    )
    assert stale_pyc.is_file()
    if sentinel_pyc is not None:
        assert sentinel_pyc.read_bytes() == b"sentinel"


def test_2709_run_pytest_retries_windows_ntstatus_crash_within_single_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    tree = tmp_path / "tree"
    _write_files(tree, {"tests/test_sample.py": "def test_sample():\n    pass\n"})
    junit_xml = (
        '<testsuite><testcase classname="tests.test_sample" name="test_sample"/>'
        "</testsuite>"
    )

    monkeypatch.setattr("scripts.ci_bugfix_red_green.sys.platform", "win32")

    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    transient_timeouts: list[float] = []

    def transient_crash(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        transient_timeouts.append(float(kwargs["timeout"]))  # type: ignore[arg-type]
        if len(transient_timeouts) == 1:
            clock[0] += 7.0
            return subprocess.CompletedProcess(command, 3221226505, "", "")
        (tmp_path / "transient.xml").write_text(junit_xml, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, ".", "")

    monkeypatch.setattr("scripts.ci_bugfix_red_green.subprocess.run", transient_crash)
    recovered = run_pytest(
        tree,
        ["tests/test_sample.py"],
        junit_path=tmp_path / "transient.xml",
        basetemp=tmp_path / "bt-transient",
        timeout=10.0,
    )
    assert transient_timeouts == [10.0, 3.0]
    assert recovered.exit_code == 0
    assert recovered.passed == {("tests.test_sample", "test_sample")}

    exhausted_timeouts: list[float] = []

    def exhausted_crash(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        exhausted_timeouts.append(float(kwargs["timeout"]))  # type: ignore[arg-type]
        clock[0] += 12.0
        return subprocess.CompletedProcess(command, 3221226505, "", "")

    monkeypatch.setattr("scripts.ci_bugfix_red_green.subprocess.run", exhausted_crash)
    exhausted = run_pytest(
        tree,
        ["tests/test_sample.py"],
        junit_path=tmp_path / "exhausted.xml",
        basetemp=tmp_path / "bt-exhausted",
        timeout=10.0,
    )
    assert exhausted_timeouts == [10.0]
    assert exhausted.exit_code == 3221226505

    persistent_calls: list[int] = []

    def persistent_crash(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        persistent_calls.append(len(persistent_calls) + 1)
        clock[0] += 1.0
        return subprocess.CompletedProcess(command, 3221225794, "", "DLL init failed")

    monkeypatch.setattr("scripts.ci_bugfix_red_green.subprocess.run", persistent_crash)
    failed = run_pytest(
        tree,
        ["tests/test_sample.py"],
        junit_path=tmp_path / "persistent.xml",
        basetemp=tmp_path / "bt-persistent",
        timeout=10.0,
    )
    assert len(persistent_calls) == 2
    assert failed.exit_code == 3221225794
    assert "DLL init failed" in failed.stderr

    normal_calls: list[int] = []

    def normal_failure(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        normal_calls.append(len(normal_calls) + 1)
        return subprocess.CompletedProcess(command, 1, "1 failed", "")

    monkeypatch.setattr("scripts.ci_bugfix_red_green.subprocess.run", normal_failure)
    ordinary = run_pytest(
        tree,
        ["tests/test_sample.py"],
        junit_path=tmp_path / "ordinary.xml",
        basetemp=tmp_path / "bt-ordinary",
        timeout=10.0,
    )
    assert len(normal_calls) == 1
    assert ordinary.exit_code == 1


def test_2709_pytest_config_path_matches_pytest_precedence_and_table_checks(
    tmp_path: Path,
) -> None:
    from scripts import ci_bugfix_red_green

    config_path_fn = getattr(ci_bugfix_red_green, "_pytest_config_path", None)
    assert config_path_fn is not None
    basetemp = tmp_path / "bt" / "run"

    # Non-table [tool.pytest] or empty [tool.pytest] must not block fallback to tox.ini.
    non_table = tmp_path / "non-table"
    _write_files(
        non_table,
        {
            "pyproject.toml": '[tool]\npytest = "not-a-table"\n',
            "tox.ini": "[pytest]\n",
        },
    )
    assert config_path_fn(non_table, basetemp) == non_table / "tox.ini"

    empty_table = tmp_path / "empty-table"
    _write_files(
        empty_table,
        {
            "pyproject.toml": '[tool.pytest]\nini_options = "not-a-table"\n',
            "setup.cfg": "[tool:pytest]\n",
        },
    )
    assert config_path_fn(empty_table, basetemp) == empty_table / "setup.cfg"

    # Valid [tool.pytest.ini_options] and [tool.pytest] tables are recognized.
    ini_mode = tmp_path / "ini-mode"
    _write_files(ini_mode, {"pyproject.toml": "[tool.pytest.ini_options]\n"})
    assert config_path_fn(ini_mode, basetemp) == ini_mode / "pyproject.toml"

    toml_mode = tmp_path / "toml-mode"
    _write_files(toml_mode, {"pyproject.toml": '[tool.pytest]\naddopts = ["-q"]\n'})
    assert config_path_fn(toml_mode, basetemp) == toml_mode / "pyproject.toml"

    # Precedence matches pytest 9.2: pytest.toml > .pytest.toml > pytest.ini > .pytest.ini > pyproject.toml.
    prec = tmp_path / "precedence"
    ordered = (
        ("pytest.toml", '[pytest]\naddopts = ["-m", "not skipped_marker"]\n'),
        (".pytest.toml", "[pytest]\n"),
        ("pytest.ini", "[pytest]\n"),
        (".pytest.ini", "[pytest]\n"),
        (
            "pyproject.toml",
            '[tool.pytest.ini_options]\naddopts = "--nonexistent-lower-precedence"\n',
        ),
        ("tox.ini", "[pytest]\n"),
        ("setup.cfg", "[tool:pytest]\n"),
    )
    _write_files(
        prec,
        {
            **dict(ordered),
            "tests/test_local.py": "def test_local():\n    assert True\n",
        },
    )
    result = run_pytest(
        prec,
        ["tests/test_local.py"],
        junit_path=tmp_path / "prec.xml",
        basetemp=tmp_path / "prec-bt",
    )
    assert result.exit_code == 0, result.stderr or result.stdout
    assert result.passed == {("tests.test_local", "test_local")}

    for filename, _ in ordered:
        assert config_path_fn(prec, basetemp) == prec / filename
        (prec / filename).unlink()
    fallback = config_path_fn(prec, basetemp)
    assert fallback.parent == basetemp.parent
    assert fallback.name == f"{basetemp.name}-empty.ini"


def test_2290_preflight_selects_changed_gui_app_test_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    app = "/".join(("gui", "app"))
    tests = f"{app}/tests/"
    _write_files(
        repo, {tests + "removed.test.mjs": "", tests + "unchanged.test.mjs": ""}
    )
    parent = _commit(repo, "existing desktop app tests")
    _write_files(
        repo,
        {
            tests + "added.test.mjs": "// new ESM test\n",
            tests + "ignored.test.js": "// not discovered by run-node-tests.mjs\n",
            tests + "ignored.test.ts": "// not discovered by run-node-tests.mjs\n",
            tests + "removed.test.mjs": None,
            tests + "example-bundle.mjs": "// fixture helper\n",
            tests + "support/nested.test.mjs": "// nested helper not discovered\n",
            f"{app}/scripts/dev.test.mjs": "// outside the test directory\n",
        },
    )
    head = _commit(repo, "change desktop app tests")

    _, targets, failure = plan_changed_tests(repo, parent, head, repo, [2722])
    assert failure is None
    assert targets == [tests + "added.test.mjs"]

    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert (
        bugfix_main(
            [
                "preflight",
                "--repo",
                str(repo),
                "--base",
                parent,
                "--head",
                head,
                "--bug-issues",
                "[2722]",
            ]
        )
        == 0
    )
    assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
        "python": "false",
        "gui": "true",
        "app": "true",
        "browser": "false",
    }


@pytest.mark.parametrize(
    ("test_change", "want"),
    [
        pytest.param(
            'test("#2722: deduplicates watch events", () => {\n'
            '  assert.ok(process.env.XDG_DATA_HOME?.includes("wgsextract-gui-app-replay-"));\n'
            "  assert.equal(watchCount(), 1);\n"
            "});",
            "red-green",
            id="added-app-mjs-red-green",
        ),
        pytest.param(
            'test("existing context", () => assert.equal(watchCount(), 1, "strengthened"));',
            "red-green",
            id="edited-app-mjs-red-green",
        ),
        pytest.param(
            'test("weak assertion", () => assert.ok(watchCount() >= 1));',
            "green-green",
            id="green-on-parent-fails-closed",
        ),
        pytest.param(
            'test("missing export", async () => await import(`../scripts/${watchCount()}.mjs`));',
            "red-green-collection",
            id="runtime-import-error-fails-closed",
        ),
    ],
)
def test_2290_fixture_repo_replays_changed_gui_app_tests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
    test_change: str,
    want: str,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    gui_next = "/".join(("gui", "next"))
    gui_app = "/".join(("gui", "app"))
    source = f"{gui_app}/scripts/dev.mjs"
    test = f"{gui_app}/tests/dev-runner.test.mjs"
    imports = (
        'import test from "node:test";\n'
        'import assert from "node:assert/strict";\n'
        'import { watchCount } from "../scripts/dev.mjs";\n'
    )
    untouched = 'test("untouched sibling", () => { throw new Error("must be filtered out"); });\n'
    context = 'test("existing context", () => assert.ok(watchCount() >= 1));\n'
    _write_files(
        repo,
        {
            f"{gui_next}/package.json": '{"type":"module"}',
            f"{gui_app}/package.json": '{"type":"module"}',
            source: "export function watchCount() { return 2; }\n",
            f"{gui_app}/scripts/1.mjs": "export const ok = true;\n",
            f"{gui_app}/tests/unchanged.test.mjs": "throw new Error('must not run');\n",
            test: imports + untouched + context,
            ".gitignore": "node_modules/\n",
        },
    )
    parent = _commit(repo, "desktop app with bug and existing test")
    replaced_context = "" if "existing context" in test_change else context
    _write_files(
        repo,
        {
            source: "export function watchCount() { return 1; }\n",
            test: imports + untouched + replaced_context + test_change + "\n",
        },
    )
    head = _commit(repo, "fix desktop app script and update test")

    def seed_parser(tree: Path) -> None:
        _write_files(
            tree, {f"{gui_next}/node_modules/typescript/index.js": typescript_entry}
        )

    monkeypatch.setattr("scripts.ci_bugfix_red_green.prepare_gui_parser", seed_parser)
    monkeypatch.setattr(
        "scripts.ci_bugfix_red_green.prepare_gui", lambda _tree, _targets: None
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2722])
    assert verdict.targets == (test,)
    assert verdict.classification == want, verdict.summary
    if want == "red-green":
        assert verdict.passed, verdict.summary
        assert len(verdict.red_tests) == 1
        assert verdict.red_tests[0].startswith(f"{test}.")
    else:
        assert not verdict.passed
        assert verdict.red_tests == ()
    assert _worktree_count(repo) == 1


def test_2290_prepare_gui_installs_and_builds_app_only_for_app_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "tree"
    gui_next = "/".join(("gui", "next"))
    gui_app = "/".join(("gui", "app"))
    _write_files(
        tree,
        {
            f"{gui_next}/package.json": '{"type":"module"}',
            f"{gui_next}/package-lock.json": '{"lockfileVersion":3}',
            f"{gui_app}/package.json": json.dumps(
                {"type": "module", "scripts": {"build": "node scripts/build.mjs"}}
            ),
            f"{gui_app}/package-lock.json": '{"lockfileVersion":3}',
        },
    )
    npm_path = "/fake/bin/npm.cmd" if sys.platform == "win32" else "/fake/bin/npm"
    monkeypatch.setattr(ci_bugfix_gui, "_npm_executable", lambda: npm_path)
    calls: list[tuple[list[str], Path, dict[str, str] | None]] = []

    def fake_setup(
        command: list[str],
        cwd: Path,
        *,
        input_text: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        del input_text
        calls.append((command, cwd, env))
        if command == [npm_path, "ci", "--ignore-scripts"] and cwd == tree / gui_next:
            (cwd / "node_modules" / "typescript").mkdir(parents=True, exist_ok=True)
        return "{}" if "ci_bugfix_node_cases.mjs" in " ".join(command) else ""

    monkeypatch.setattr(ci_bugfix_gui, "_setup", fake_setup)

    # gui/next-only targets never install or build gui/app.
    ci_bugfix_gui.prepare_gui(tree, [f"{gui_next}/tests/value.test.ts"])
    assert [(cmd, cwd) for cmd, cwd, _ in calls] == [
        ([npm_path, "ci", "--ignore-scripts"], tree / gui_next)
    ]

    # gui/app-only targets install and build gui/app with WGSE_PYTHON set.
    calls.clear()
    shutil.rmtree(tree / gui_next / "node_modules", ignore_errors=True)
    ci_bugfix_gui.prepare_gui(tree, [f"{gui_app}/tests/dev-runner.test.mjs"])
    assert [(cmd, cwd) for cmd, cwd, _ in calls] == [
        ([npm_path, "ci", "--ignore-scripts"], tree / gui_app),
        ([npm_path, "run", "build"], tree / gui_app),
    ]
    build_env = calls[1][2]
    assert build_env is not None
    assert build_env["WGSE_PYTHON"] == sys.executable

    # changed_gui_cases installs gui/next's TypeScript 5 parser once when missing.
    calls.clear()
    ci_bugfix_gui.changed_gui_cases(
        tree,
        [{"file": f"{gui_app}/tests/dev-runner.test.mjs", "before": "", "after": ""}],
    )
    assert [(cmd, cwd) for cmd, cwd, _ in calls] == [
        ([npm_path, "ci", "--ignore-scripts"], tree / gui_next),
        (
            ["node", str(ci_bugfix_gui.SCRIPTS / "ci_bugfix_node_cases.mjs")],
            tree / gui_next,
        ),
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX symlink venv check")
def test_2290_app_build_env_preserves_venv_symlink_and_resolves_npm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_bin = tmp_path / "real" / "python3"
    real_bin.parent.mkdir(parents=True)
    real_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_python = venv_bin / "python"
    venv_python.symlink_to(real_bin)

    monkeypatch.setattr(ci_bugfix_gui.sys, "executable", str(venv_python))
    env = ci_bugfix_gui._app_build_env()
    assert env["WGSE_PYTHON"] == str(venv_python)
    assert env["PATH"].split(os.pathsep)[0] == str(venv_bin)

    monkeypatch.setattr(
        ci_bugfix_gui.shutil,
        "which",
        lambda name: "C:/nodejs/npm.cmd" if name == "npm.cmd" else None,
    )
    assert ci_bugfix_gui._npm_executable() == "C:/nodejs/npm.cmd"


def test_2290_gui_app_build_emits_dist_and_leaves_repo_checkout_untouched(
    tmp_path: Path,
    typescript_entry: str,
) -> None:
    if not (shutil.which("npm") or shutil.which("npm.cmd")):
        pytest.skip("requires npm for locked dependency installation")
    repo, _ = _make_fixture_repo(tmp_path)
    gui_next = str(ci_bugfix_gui.GUI_ROOT)
    gui_app = str(ci_bugfix_gui.APP_ROOT)
    app_pkg_files = _locked_local_node_dependency(
        gui_app, "app-helper", "module.exports = { offset: 1 };\n"
    )
    app_pkg = json.loads(app_pkg_files[f"{gui_app}/package.json"])
    app_pkg["type"] = "module"
    app_pkg["scripts"] = {"build": "node scripts/build.mjs"}
    app_pkg_files[f"{gui_app}/package.json"] = json.dumps(app_pkg)
    app_lock = json.loads(app_pkg_files[f"{gui_app}/package-lock.json"])
    app_lock["packages"][""] = app_pkg
    app_pkg_files[f"{gui_app}/package-lock.json"] = json.dumps(app_lock)

    build_script = (
        'import { copyFileSync, mkdirSync } from "node:fs";\n'
        'if (!process.env.WGSE_PYTHON) throw new Error("missing WGSE_PYTHON");\n'
        'mkdirSync("dist/shared", { recursive: true });\n'
        'copyFileSync("shared/calc.mjs", "dist/shared/calc.js");\n'
    )
    _write_files(
        repo,
        {
            ".gitignore": "node_modules/\ndist/\ngui/app/shared/generated/\n",
            **_locked_local_node_dependency(gui_next, "typescript", typescript_entry),
            **app_pkg_files,
            f"{gui_app}/scripts/build.mjs": build_script,
            f"{gui_app}/shared/calc.mjs": "export const value = 0;\n",
        },
    )
    parent = _commit(repo, "parent app with build script and buggy shared module")
    test_path = f"{gui_app}/tests/calc.test.mjs"
    _write_files(
        repo,
        {
            f"{gui_app}/shared/calc.mjs": "export const value = 1;\n",
            test_path: (
                'import test from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { value } from "../dist/shared/calc.js";\n'
                'test("reads built dist module", () => assert.equal(value, 1));\n'
            ),
        },
    )
    head = _commit(repo, "fix shared module and add dist-importing test")

    # Seed pre-existing gitignored files in `--repo` and keep HEAD clean so replay
    # must isolate mutations inside disposable worktrees instead of touching `--repo`.
    sentinels = {
        f"{gui_app}/node_modules/sentinel.txt": "keep-app-node-modules\n",
        f"{gui_app}/dist/sentinel.txt": "keep-app-dist\n",
        f"{gui_app}/shared/generated/server-transport.ts": "// keep-generated\n",
        f"{gui_next}/node_modules/sentinel.txt": "keep-next-node-modules\n",
    }
    _write_files(repo, sentinels)
    assert (
        subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=repo, text=True, encoding="utf-8"
        ).strip()
        == ""
    )

    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2722])
    assert verdict.passed, verdict.summary
    assert verdict.classification == "red-green", verdict.summary
    assert verdict.red_tests == (f"{test_path}.4:1::reads built dist module",)
    for rel, expected in sentinels.items():
        assert (repo / rel).read_text(encoding="utf-8") == expected
    assert not (repo / f"{gui_app}/dist/shared/calc.js").exists()
    assert _worktree_count(repo) == 1


def test_2290_changed_gui_cases_runs_on_trusted_parent_before_prepare_gui(
    tmp_path: Path,
    typescript_entry: str,
) -> None:
    if not (shutil.which("npm") or shutil.which("npm.cmd")):
        pytest.skip("requires npm for locked dependency installation")
    gui_next = str(ci_bugfix_gui.GUI_ROOT)
    gui_app = str(ci_bugfix_gui.APP_ROOT)

    # Case 1: cosmetic-only edit with a failing head build script must fail closed
    # as no-head-passes without ever running head's prepare_gui / npm run build.
    repo_cosmetic, _ = _make_fixture_repo(tmp_path / "cosmetic")
    app_pkg_files = _locked_local_node_dependency(
        gui_app, "app-helper", "module.exports = 1;\n"
    )
    test_path = f"{gui_app}/tests/dev-runner.test.mjs"
    _write_files(
        repo_cosmetic,
        {
            ".gitignore": "node_modules/\n",
            **_locked_local_node_dependency(gui_next, "typescript", typescript_entry),
            **app_pkg_files,
            f"{gui_app}/scripts/dev.mjs": "export const ok = true;\n",
            test_path: (
                'import test from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { ok } from "../scripts/dev.mjs";\n'
                'test("old title", () => assert.equal(ok, true));\n'
            ),
        },
    )
    parent_cosmetic = _commit(repo_cosmetic, "parent with working app test")
    poisoned_pkg = json.loads(app_pkg_files[f"{gui_app}/package.json"])
    poisoned_pkg["type"] = "module"
    poisoned_pkg["scripts"] = {"build": 'node -e "process.exit(99)"'}
    _write_files(
        repo_cosmetic,
        {
            f"{gui_app}/package.json": json.dumps(poisoned_pkg),
            test_path: (
                'import test from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { ok } from "../scripts/dev.mjs";\n'
                "// cosmetic comment and title change only\n"
                'test("new title", () => assert.equal(ok, true));\n'
            ),
        },
    )
    head_cosmetic = _commit(
        repo_cosmetic, "cosmetic test edit with failing head build script"
    )

    # Case 2: head tampering with gui/next's typescript dependency does not affect
    # case selection because changed_gui_cases loads typescript from trusted parent.
    repo_tamper, _ = _make_fixture_repo(tmp_path / "tamper")
    app_pkg_clean = _locked_local_node_dependency(
        gui_app, "app-helper", "module.exports = 1;\n"
    )
    clean_pkg = json.loads(app_pkg_clean[f"{gui_app}/package.json"])
    clean_pkg["type"] = "module"
    app_pkg_clean[f"{gui_app}/package.json"] = json.dumps(clean_pkg)
    clean_lock = json.loads(app_pkg_clean[f"{gui_app}/package-lock.json"])
    clean_lock["packages"][""] = clean_pkg
    app_pkg_clean[f"{gui_app}/package-lock.json"] = json.dumps(clean_lock)
    _write_files(
        repo_tamper,
        {
            ".gitignore": "node_modules/\n",
            **_locked_local_node_dependency(gui_next, "typescript", typescript_entry),
            **app_pkg_clean,
            f"{gui_app}/scripts/dev.mjs": "export const val = 0;\n",
        },
    )
    parent_tamper = _commit(repo_tamper, "trusted parent with valid ts parser")
    _write_files(
        repo_tamper,
        {
            f"{gui_next}/local/index.js": 'throw new Error("head parser must not load");\n',
            f"{gui_app}/scripts/dev.mjs": "export const val = 1;\n",
            test_path: (
                'import test from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { val } from "../scripts/dev.mjs";\n'
                'test("real fix", () => assert.equal(val, 1));\n'
            ),
        },
    )
    head_tamper = _commit(repo_tamper, "fix app and poison head ts parser")
    with ThreadPoolExecutor(max_workers=2) as pool:
        cosmetic_fut = pool.submit(
            verify_red_green,
            repo=repo_cosmetic,
            base=parent_cosmetic,
            head=head_cosmetic,
            bug_issues=[2722],
        )
        tamper_fut = pool.submit(
            verify_red_green,
            repo=repo_tamper,
            base=parent_tamper,
            head=head_tamper,
            bug_issues=[2722],
        )
        cosmetic_verdict = cosmetic_fut.result()
        tamper_verdict = tamper_fut.result()
    assert not cosmetic_verdict.passed
    assert cosmetic_verdict.classification == "no-head-passes"
    assert _worktree_count(repo_cosmetic) == 1
    assert tamper_verdict.passed, tamper_verdict.summary
    assert tamper_verdict.classification == "red-green"
    assert tamper_verdict.red_tests == (f"{test_path}.4:1::real fix",)
    assert _worktree_count(repo_tamper) == 1


def test_2290_mixed_next_and_app_same_filename_cases_do_not_collide(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    typescript_entry: str,
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    gui_next = "/".join(("gui", "next"))
    gui_app = "/".join(("gui", "app"))
    next_test = f"{gui_next}/tests/shared.test.mjs"
    app_test = f"{gui_app}/tests/shared.test.mjs"
    _write_files(
        repo,
        {
            f"{gui_next}/package.json": '{"type":"module"}',
            f"{gui_next}/tests/use-catalogues.mjs": "",
            f"{gui_next}/src/val.mjs": "export const val = 1;\n",
            f"{gui_app}/package.json": '{"type":"module"}',
            f"{gui_app}/scripts/val.mjs": "export const val = 0;\n",
            ".gitignore": "node_modules/\n",
        },
    )
    parent = _commit(repo, "parent with app bug and green next module")
    _write_files(
        repo,
        {
            f"{gui_app}/scripts/val.mjs": "export const val = 1;\n",
            next_test: (
                'import { test } from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { val } from "../src/val.mjs";\n'
                'test("same title", () => assert.equal(val, 1));\n'
            ),
            app_test: (
                'import test from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { val } from "../scripts/val.mjs";\n'
                'test("same title", () => assert.equal(val, 1));\n'
            ),
        },
    )
    head = _commit(repo, "add same-named tests in gui/next and gui/app")

    def seed_parser(tree: Path) -> None:
        _write_files(
            tree, {f"{gui_next}/node_modules/typescript/index.js": typescript_entry}
        )

    monkeypatch.setattr("scripts.ci_bugfix_red_green.prepare_gui_parser", seed_parser)
    monkeypatch.setattr(
        "scripts.ci_bugfix_red_green.prepare_gui", lambda _tree, _targets: None
    )
    verdict = verify_red_green(repo=repo, base=parent, head=head, bug_issues=[2722])
    assert verdict.passed, verdict.summary
    assert verdict.classification == "red-green"
    assert verdict.red_tests == (f"{app_test}.4:1::same title",)
    assert _worktree_count(repo) == 1


@pytest.mark.parametrize("workers", [0, 2])
@pytest.mark.parametrize("failure", ["assertion", "import", "setup", "flaky-import"])
def test_2981_parent_recovers_only_selected_red_after_node_collection_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int, failure: str
) -> None:
    from scripts.ci_bugfix_verdict import evaluate_red_green

    repo, _ = _make_fixture_repo(tmp_path)
    targets = [
        "tests/test_good.py::test_selected",
        "tests/test_unloadable.py::test_selected",
    ]
    good = "def test_selected():\n    assert True\n"
    _write_files(repo, {path.split("::")[0]: good for path in targets})
    args = ("-p", "xdist", "-n", str(workers)) if workers else ()
    budgets = []
    run = subprocess.run

    def recorded_run(command, **kwargs):
        if command[1:3] == ["-m", "pytest"]:
            budgets.append(kwargs["timeout"])
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", recorded_run)

    def replay(name, parent=False):
        return run_pytest(
            repo,
            targets,
            junit_path=tmp_path / f"{name}.xml",
            basetemp=tmp_path / name,
            timeout=30,
            extra_args=(*args, *bugfix_red_green_mod.PARENT_PYTEST_ARGS)
            if parent
            else args,
        )

    head = replay("head")
    assert head.passed_cleanly
    if failure == "assertion":
        good = "def test_selected():\n    assert False, 'selected red'\n"
    elif failure == "setup":
        good = "import pytest\n@pytest.fixture\ndef broken():\n    raise RuntimeError('setup only')\ndef test_selected(broken):\n    pass\n"
    bad = "raise ImportError('unloadable')\n"
    if failure == "flaky-import":
        bad = (
            "import os\nfrom pathlib import Path\n"
            "marker = Path('import-' + os.environ.get('PYTEST_XDIST_WORKER', 'serial'))\n"
            "if not marker.exists():\n    marker.touch()\n    raise ImportError('first import')\n"
            "def test_selected():\n    assert True\n"
            "class TestUnselected:\n    def test_red(self):\n        assert False, 'unselected red'\n"
            "    def test_green(self):\n        pass\n"
        )
    _write_files(repo, {"tests/test_good.py": good, "tests/test_unloadable.py": bad})
    budgets.clear()
    parent = replay("parent", parent=True)
    assert len(budgets) == 2, parent.stdout + parent.stderr
    assert 0 < budgets[1] < budgets[0] == 30
    assert (
        "",
        "tests.test_unloadable",
        "collection failure",
    ) in parent.collection_errors
    assert all(
        not case[0].startswith("tests.test_unloadable")
        for case in parent.passed | parent.failed | parent.skipped
    )
    verdict = evaluate_red_green(
        head, parent, targets=targets, parent_sha="123456789abc"
    )
    if failure == "assertion":
        assert verdict.red_tests == ("tests.test_good::test_selected",), verdict.summary
        assert verdict.passed
    else:
        assert not verdict.passed, verdict.summary
        assert not parent.failed
        assert parent.passed == (
            frozenset()
            if failure == "setup"
            else frozenset({("tests.test_good", "test_selected")})
        )
    if failure == "flaky-import":
        assert (
            "unselected red" in parent.stdout
        )  # It loaded on retry, but cannot supply evidence.


def test_2981_ordinary_parent_setup_verdict_is_unchanged(tmp_path: Path) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "tests/test_setup.py": "import pytest\n@pytest.fixture\ndef broken():\n    raise RuntimeError('setup only')\ndef test_selected(broken):\n    pass\n"
        },
    )
    result = run_pytest(
        repo,
        ["tests/test_setup.py::test_selected"],
        junit_path=tmp_path / "setup.xml",
        basetemp=tmp_path / "setup",
        extra_args=bugfix_red_green_mod.PARENT_PYTEST_ARGS,
    )
    assert result.failed == frozenset({("tests.test_setup", "test_selected")})


@pytest.mark.parametrize("mode", ["head", "executed", "deadline"])
def test_2981_collection_recovery_does_not_change_other_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    repo, _ = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "tests/test_good.py": "def test_red():\n    assert False\n",
            "tests/test_bad.py": "raise ImportError('unloadable')\n",
        },
    )
    targets = ["tests/test_good.py::test_red", "tests/test_bad.py"]
    if mode != "executed":
        targets[1] += "::test_selected"
    run = subprocess.run
    calls = []
    clock = time.monotonic
    elapsed = 0

    def recorded_run(command, **kwargs):
        nonlocal elapsed
        result = run(command, **kwargs)
        if command[1:3] == ["-m", "pytest"]:
            calls.append(command)
            if mode == "deadline":
                elapsed = 31
        return result

    monkeypatch.setattr(subprocess, "run", recorded_run)
    monkeypatch.setattr(time, "monotonic", lambda: clock() + elapsed)
    result = run_pytest(
        repo,
        targets,
        junit_path=tmp_path / "result.xml",
        basetemp=tmp_path / "run",
        timeout=30,
        extra_args=() if mode == "head" else bugfix_red_green_mod.PARENT_PYTEST_ARGS,
    )
    assert len(calls) == 1
    assert result.collection_errors
    assert bool(result.failed) == (mode == "executed")


@pytest.mark.parametrize("crash", [False, True])
def test_2981_automatic_xdist_collection_recovery_keeps_runner_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: bool
) -> None:
    from scripts.ci_bugfix_verdict import evaluate_red_green

    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    repo, _ = _make_fixture_repo(tmp_path)
    targets = [
        f"tests/test_{name}.py::test_selected"
        for name in ("red", "runner", "green", "unloadable")
    ]
    good = (
        "import os\n"
        "def test_selected():\n"
        "    assert os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw')\n"
    )
    _write_files(repo, {target.partition("::")[0]: good for target in targets})
    commands = []
    run = subprocess.run

    def recorded_run(command, **kwargs):
        if command[1:3] == ["-m", "pytest"]:
            commands.append(command)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", recorded_run)
    head = run_pytest(
        repo, targets, junit_path=tmp_path / "head.xml", basetemp=tmp_path / "head"
    )
    assert head.passed_cleanly, head.stdout + head.stderr
    _write_files(
        repo,
        {
            "tests/test_red.py": good + "    assert False, 'selected red'\n",
            "tests/test_runner.py": good + ("    os._exit(137)\n" if crash else ""),
            "tests/test_unloadable.py": "raise ImportError('unloadable')\n",
        },
    )
    commands.clear()
    parent = run_pytest(
        repo,
        targets,
        junit_path=tmp_path / "parent.xml",
        basetemp=tmp_path / "parent",
        extra_args=bugfix_red_green_mod.PARENT_PYTEST_ARGS,
    )
    assert len(commands) == 2, parent.stdout + parent.stderr
    for command in commands:
        assert command[command.index("-n") + 1] == "2"
        assert command[command.index("--dist") + 1] == "loadgroup"
    assert "tests/test_unloadable.py::test_selected" in commands[0]
    assert "tests/test_unloadable.py" in commands[1]
    assert (
        "",
        "tests.test_unloadable",
        "collection failure",
    ) in parent.collection_errors
    verdict = evaluate_red_green(
        head, parent, targets=targets, parent_sha="123456789abc"
    )
    if crash:
        assert parent.runner_errors
        assert not verdict.passed, verdict.summary
        assert verdict.classification == "parent-error"
    else:
        assert not parent.runner_errors
        assert verdict.passed, verdict.summary
        assert verdict.red_tests == ("tests.test_red::test_selected",)


def test_2981_timeout_during_collection_recovery_keeps_original_import_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.ci_bugfix_verdict import evaluate_red_green

    repo, _ = _make_fixture_repo(tmp_path)
    targets = [
        "tests/test_body.py::test_selected",
        "tests/test_unloadable.py::test_selected",
    ]
    _write_files(
        repo,
        {
            target.partition("::")[0]: "def test_selected():\n    pass\n"
            for target in targets
        },
    )
    head = run_pytest(
        repo, targets, junit_path=tmp_path / "head.xml", basetemp=tmp_path / "head"
    )
    assert head.passed_cleanly
    started = repo / "body-started"
    _write_files(
        repo,
        {
            "tests/test_body.py": (
                "import time\nfrom pathlib import Path\n"
                "def test_selected():\n"
                "    Path('body-started').touch()\n"
                "    time.sleep(30)\n"
            ),
            "tests/test_unloadable.py": "raise ImportError('unloadable')\n",
        },
    )
    triggered = False

    class TimeoutAfterReplayBodyStarts(subprocess.Popen[str]):
        def communicate(self, input=None, timeout=None):
            nonlocal triggered
            if "tests/test_unloadable.py" not in self.args or triggered:
                return super().communicate(input=input, timeout=timeout)
            # Keep collection/startup out of this injected timeout: the recovery
            # must actually reach the selected test body before it is interrupted.
            deadline = time.monotonic() + timeout
            while not started.is_file():
                assert self.poll() is None, "recovery exited before the test body"
                assert time.monotonic() < deadline, "recovery never reached the body"
                time.sleep(0.01)
            triggered = True
            return super().communicate(input=input, timeout=0.05)

    monkeypatch.setattr(subprocess, "Popen", TimeoutAfterReplayBodyStarts)
    parent = run_pytest(
        repo,
        targets,
        junit_path=tmp_path / "parent.xml",
        basetemp=tmp_path / "parent",
        extra_args=bugfix_red_green_mod.PARENT_PYTEST_ARGS,
        timeout=30,
    )
    assert triggered and started.is_file()
    assert parent.timed_out
    assert parent.exit_code == -1
    assert (
        "",
        "tests.test_unloadable",
        "collection failure",
    ) in parent.collection_errors
    verdict = evaluate_red_green(
        head, parent, targets=targets, parent_sha="123456789abc"
    )
    assert not verdict.passed, verdict.summary
    assert not verdict.red_tests


@pytest.mark.parametrize("workers", [0, 2])
@pytest.mark.parametrize("unloadable", [True, False])
def test_2981_module_skip_does_not_block_collection_recovery(
    tmp_path: Path, workers: int, unloadable: bool
) -> None:
    """A module skipped while collecting ran nothing, so the abort still hides red."""
    repo, _ = _make_fixture_repo(tmp_path)
    _write_files(
        repo,
        {
            "tests/test_good.py": "def test_selected():\n    assert False, 'selected red'\n",
            "tests/test_unloadable.py": "raise ImportError('unloadable')\n",
            "tests/test_skipped.py": (
                "import pytest\n"
                "pytest.skip('not on this platform', allow_module_level=True)\n"
            ),
        },
    )
    parent = run_pytest(
        repo,
        [
            "tests/test_good.py::test_selected",
            # Only a node ID makes the aborted run record the module's skip.
            "tests/test_skipped.py::test_selected",
            *(["tests/test_unloadable.py::test_selected"] if unloadable else []),
        ],
        junit_path=tmp_path / "parent.xml",
        basetemp=tmp_path / "parent",
        timeout=30,
        extra_args=(
            *(("-p", "xdist", "-n", str(workers)) if workers else ()),
            *bugfix_red_green_mod.PARENT_PYTEST_ARGS,
        ),
    )
    assert parent.failed == {("tests.test_good", "test_selected")}
    assert not parent.passed
    assert bool(parent.collection_errors) == unloadable
