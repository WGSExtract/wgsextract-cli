"""Regression tests for scripts/mutation_sample.py (#2297)."""

from __future__ import annotations

import os
import py_compile
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import psutil
import pytest

from scripts import mutation_sample
from scripts.mutation_sample import ModuleScore, Mutant, compare


@pytest.fixture(autouse=True)
def _fast_child_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    # Child pytest runs execute tiny synthetic modules that only need built-in plugins.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")


def _process_is_alive(pid: int) -> bool:
    # A dead descendant can retain its PID until its new parent reaps it.
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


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
    source = "left = 'one'\nright = 'one'\nis_one = left == right\n"
    module.write_text(source, encoding="utf-8")
    (tmp_path / "test_sample_mod.py").write_text(
        "import sample_mod\n\ndef test_is_one():\n    assert sample_mod.is_one\n",
        encoding="utf-8",
    )
    eq_site = next(
        index
        for index, label in enumerate(mutation_sample.mutation_sites(source))
        if "Eq -> NotEq" in label
    )
    assert len(mutation_sample.mutant(source, eq_site).encode()) == len(source.encode())

    # A same-size write must keep the timestamp encoded in the seeded pyc,
    # even if baseline pytest takes several seconds.
    fixed_time = 1_700_000_000
    original_write_text = Path.write_text

    def write_with_fixed_mtime(path, *args, **kwargs):
        result = original_write_text(path, *args, **kwargs)
        if path == module:
            os.utime(path, (fixed_time, fixed_time))
        return result

    monkeypatch.setattr(Path, "write_text", write_with_fixed_mtime)
    os.utime(module, (fixed_time, fixed_time))
    # Seed timestamp bytecode even when SOURCE_DATE_EPOCH is set.
    if use_pycache_prefix:
        pyc_prefix = tmp_path / "pyc-prefix"
        subprocess.run(
            [
                sys.executable,
                "-c",
                f"import py_compile; py_compile.compile({str(module)!r}, doraise=True, "
                "invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)",
            ],
            env={**os.environ, "PYTHONPYCACHEPREFIX": str(pyc_prefix)},
            check=True,
        )
        monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(pyc_prefix))
    else:
        monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
        py_compile.compile(
            str(module),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
    monkeypatch.setattr(mutation_sample, "ROOT", tmp_path)

    result = mutation_sample.score(
        "sample_mod.py", ["test_sample_mod.py"], count=1, seed=1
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


@pytest.mark.parametrize("mode", ["timeout", "interrupt"])
def test_2454_timeout_and_interrupt_kill_sleeping_child_before_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    module = tmp_path / "hang_mod.py"
    original_source = "HANG = False\n"
    mutated_source = "HANG = True\n"
    module.write_text(original_source, encoding="utf-8")
    pid_file = tmp_path / "child.pid"
    (tmp_path / "test_hang_mod.py").write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "import hang_mod\n"
        "def test_hang():\n"
        "    if not hang_mod.HANG:\n"
        "        return\n"
        "    child = subprocess.Popen(\n"
        "        [sys.executable, '-c', 'import time; time.sleep(60)']\n"
        "    )\n"
        f"    target = Path({str(pid_file)!r})\n"
        "    tmp = target.with_suffix('.tmp')\n"
        "    tmp.write_text(str(child.pid), encoding='utf-8')\n"
        "    tmp.replace(target)\n"
        "    child.wait()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mutation_sample, "ROOT", tmp_path)

    real_popen = subprocess.Popen
    observed: dict[str, Any] = {}

    class TriggerOnceChildStarts(real_popen[bytes]):
        def communicate(
            self, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            if observed.get("triggered"):
                return super().communicate(input=input, timeout=timeout)
            observed["triggered"] = True
            deadline = time.monotonic() + 30.0
            while not pid_file.is_file():
                if self.poll() is not None:
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError("sleeping child did not record its pid")
                time.sleep(0.02)
            assert pid_file.is_file()
            child_pid = int(pid_file.read_text(encoding="utf-8"))
            observed["child_pid"] = child_pid
            observed["alive_before"] = _process_is_alive(child_pid)
            if mode == "interrupt":
                raise KeyboardInterrupt
            return super().communicate(input=input, timeout=0.05)

    monkeypatch.setattr(subprocess, "Popen", TriggerOnceChildStarts)

    try:
        if mode == "timeout":
            with mutation_sample.replaced(module, mutated_source):
                passed, _ = mutation_sample.run_tests(
                    ["test_hang_mod.py"], timeout=30.0, allow_collection_errors=True
                )
                assert not passed
                # The child must already be dead before `replaced()` restores the module.
                assert module.read_text(encoding="utf-8") == mutated_source
                assert not _process_is_alive(observed["child_pid"])
        else:
            with pytest.raises(KeyboardInterrupt):
                with mutation_sample.replaced(module, mutated_source):
                    try:
                        mutation_sample.run_tests(
                            ["test_hang_mod.py"],
                            timeout=30.0,
                            allow_collection_errors=True,
                        )
                    except KeyboardInterrupt:
                        # The child must already be dead before `replaced()` restores.
                        assert module.read_text(encoding="utf-8") == mutated_source
                        assert not _process_is_alive(observed["child_pid"])
                        raise
        assert observed["alive_before"] is True
        assert module.read_text(encoding="utf-8") == original_source
    finally:
        child_pid = observed.get("child_pid")
        if isinstance(child_pid, int) and _process_is_alive(child_pid):
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(child_pid)],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                try:
                    from scripts.safe_kill import safe_kill_pid

                    safe_kill_pid(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
def test_2471_normal_pytest_exit_kills_orphan_before_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "orphan_mod.py"
    original_source = "SPAWN = False\n"
    mutated_source = "SPAWN = True\n"
    module.write_text(original_source, encoding="utf-8")
    pid_file = tmp_path / "orphan.pid"
    (tmp_path / "test_orphan_mod.py").write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "import orphan_mod\n"
        "def test_spawn_orphan():\n"
        "    assert orphan_mod.SPAWN\n"
        "    child = subprocess.Popen(\n"
        "        [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "        stdin=subprocess.DEVNULL,\n"
        "        stdout=subprocess.DEVNULL,\n"
        "        stderr=subprocess.DEVNULL,\n"
        "    )\n"
        f"    Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "    assert child.poll() is None\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mutation_sample, "ROOT", tmp_path)

    try:
        with mutation_sample.replaced(module, mutated_source):
            passed, _ = mutation_sample.run_tests(
                ["test_orphan_mod.py"], timeout=30, allow_collection_errors=True
            )

            assert passed
            assert module.read_text(encoding="utf-8") == mutated_source
            child_pid = int(pid_file.read_text(encoding="utf-8"))
            # A dead orphan may still be waiting to be reaped by its new parent.
            with suppress(psutil.NoSuchProcess):
                assert psutil.Process(child_pid).status() == psutil.STATUS_ZOMBIE
        assert module.read_text(encoding="utf-8") == original_source
    finally:
        with suppress(FileNotFoundError, psutil.NoSuchProcess):
            child = psutil.Process(int(pid_file.read_text(encoding="utf-8")))
            if child.status() != psutil.STATUS_ZOMBIE:
                child.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
def test_2497_group_probe_fails_before_the_descendant_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leader, child_pid = 2100, 2101
    kill_sent = child_exited = False
    process = Mock(spec=subprocess.Popen, pid=leader, returncode=0, stderr=None)
    child = Mock(spec=psutil.Process)
    child.is_running.return_value = True

    def group_signal(pgid: int, sig: int) -> None:
        nonlocal kill_sent
        assert pgid == leader
        if sig == signal.SIGKILL:
            kill_sent = True
        elif kill_sent:
            # macOS can no longer see the group while the killed orphan exits.
            raise PermissionError

    def advance_exit(_seconds: float) -> None:
        nonlocal child_exited
        child_exited = kill_sent

    child.status.side_effect = lambda: (
        psutil.STATUS_ZOMBIE if child_exited else psutil.STATUS_RUNNING
    )
    monkeypatch.setattr(os, "killpg", group_signal)
    monkeypatch.setattr(os, "getpgid", lambda _pid: leader)
    monkeypatch.setattr(psutil, "pids", lambda: [child_pid])
    monkeypatch.setattr(psutil, "Process", lambda _pid: child)
    monkeypatch.setattr(mutation_sample.time, "sleep", advance_exit)

    mutation_sample._terminate_process_group(process)

    assert child.status() == psutil.STATUS_ZOMBIE


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
def test_2454_interrupt_after_leader_reaped_still_kills_posix_descendant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "orphan_mod.py"
    original_source = "SPAWN = False\n"
    mutated_source = "SPAWN = True\n"
    module.write_text(original_source, encoding="utf-8")
    pid_file = tmp_path / "orphan.pid"
    (tmp_path / "test_orphan_mod.py").write_text(
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "import orphan_mod\n"
        "def test_spawn_orphan():\n"
        "    if not orphan_mod.SPAWN:\n"
        "        return\n"
        "    child = subprocess.Popen(\n"
        "        [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "        stdin=subprocess.DEVNULL,\n"
        "        stdout=subprocess.DEVNULL,\n"
        "        stderr=subprocess.DEVNULL,\n"
        "    )\n"
        f"    target = Path({str(pid_file)!r})\n"
        "    tmp = target.with_suffix('.tmp')\n"
        "    tmp.write_text(str(child.pid), encoding='utf-8')\n"
        "    tmp.replace(target)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mutation_sample, "ROOT", tmp_path)

    real_popen = subprocess.Popen
    observed: dict[str, Any] = {}

    class InterruptAfterLeaderReaped(real_popen[bytes]):
        def communicate(
            self, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            super().communicate(input=input, timeout=timeout)
            assert self.returncode is not None
            assert pid_file.is_file()
            child_pid = int(pid_file.read_text(encoding="utf-8"))
            observed["child_pid"] = child_pid
            observed["leader_reaped"] = self.returncode is not None
            observed["alive_before"] = _process_is_alive(child_pid)
            raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "Popen", InterruptAfterLeaderReaped)

    try:
        with pytest.raises(KeyboardInterrupt):
            with mutation_sample.replaced(module, mutated_source):
                try:
                    mutation_sample.run_tests(
                        ["test_orphan_mod.py"],
                        timeout=30.0,
                        allow_collection_errors=True,
                    )
                except KeyboardInterrupt:
                    # Descendant must be dead before `replaced()` restores the module.
                    assert module.read_text(encoding="utf-8") == mutated_source
                    assert not _process_is_alive(observed["child_pid"])
                    raise
        assert observed["leader_reaped"] is True
        assert observed["alive_before"] is True
        assert module.read_text(encoding="utf-8") == original_source
    finally:
        child_pid = observed.get("child_pid")
        if (
            sys.platform != "win32"
            and isinstance(child_pid, int)
            and _process_is_alive(child_pid)
        ):
            try:
                from scripts.safe_kill import safe_kill_pid

                safe_kill_pid(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("prefix", ["", "async "])
def test_3155_return_annotations_are_not_mutated(prefix):
    source = prefix + "def f() -> Literal[1]:\n    return 3\n"
    assert not any("1 -> 2" in site for site in mutation_sample.mutation_sites(source))
    assert any("3 -> 4" in site for site in mutation_sample.mutation_sites(source))


def test_3155_custom_module_requires_tests(tmp_path, capsys):
    module = tmp_path / "custom.py"
    module.write_text("x = 1\n")
    with pytest.raises(SystemExit) as error:
        mutation_sample.main(["--module", str(module)])
    assert error.value.code == 2
    assert "--tests" in capsys.readouterr().err
