"""scripts/test_smells.py flags change detectors only in newly added test lines."""

import contextlib
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import test_smells as test_smells_script
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache

CI_POLICY = True

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "test_smells.py"
_TEMPLATE_REPO: Path | None = None

OLD = """from unittest.mock import patch

from wgsextract_cli.core import utils


def test_old(monkeypatch):
    monkeypatch.setattr(utils, "_old_private", None)
    monkeypatch.setattr(
        utils,
        "public_helper",
        None,
    )
"""

NEW = """
def test_new(monkeypatch, run, cmd):
    monkeypatch.setattr(utils, "_new_private", None)
    monkeypatch.setattr(utils, "public_helper", None)
    patch("wgsextract_cli.core.utils._dotted")
    assert cmd == ["samtools", "sort", "-o", "x.bam"]
    run.assert_called_once_with(["tabix", "-l", "x.vcf.gz"], check=True)
    assert cmd[:3] == ["samtools", "sort", "-m"]  # contract: -m is per-thread RAM
    assert cmd == ["samtools", "index", "x.bam"]
    # contract: -m sets the documented per-thread memory
    assert cmd[:3] == ["samtools", "sort", "-m"]
    assert subprocess.run(["samtools", "view", "x.bam"]).returncode == 0
"""


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _build_base_repo(root: Path) -> None:
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_x.py").write_text(OLD, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "diff.mnemonicPrefix", "true")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "user.email", "t@t")
    _commit(root, "base")


@pytest.fixture(scope="module")
def _cached_base_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "test-smells-base-repo"),
        OLD.encode("utf-8"),
        source_files=(Path(__file__),),
        tools=("git",),
        names=(".git", "tests/test_x.py"),
        build=_build_base_repo,
    )


@pytest.fixture(autouse=True)
def _bind_base_repo(monkeypatch: pytest.MonkeyPatch, _cached_base_repo: Path) -> None:
    monkeypatch.setattr(sys.modules[__name__], "_TEMPLATE_REPO", _cached_base_repo)


def _smells(
    root: Path,
    encoding: str = "utf-8",
    *,
    base: str = "HEAD",
    flags: tuple[str, ...] = (),
    in_process: bool = True,
) -> subprocess.CompletedProcess[str]:
    argv = ["--base", base, "--root", str(root), *flags]
    if not in_process:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *argv],
            capture_output=True,
            encoding=encoding,
            env={**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": encoding},
        )
    out_raw = io.BytesIO()
    err_raw = io.BytesIO()
    out_stream = io.TextIOWrapper(out_raw, encoding=encoding, errors="strict")
    err_stream = io.TextIOWrapper(err_raw, encoding=encoding, errors="strict")
    try:
        with (
            contextlib.redirect_stdout(out_stream),
            contextlib.redirect_stderr(err_stream),
        ):
            rc = test_smells_script.main(argv)
        out_stream.flush()
        err_stream.flush()
    finally:
        out_stream.detach()
        err_stream.detach()
    return subprocess.CompletedProcess(
        [sys.executable, str(SCRIPT), *argv],
        rc,
        stdout=out_raw.getvalue().decode(encoding),
        stderr=err_raw.getvalue().decode(encoding),
    )


def _repo(tmp_path: Path) -> Path:
    if _TEMPLATE_REPO is not None:
        shutil.copytree(_TEMPLATE_REPO / ".git", tmp_path / ".git")
        shutil.copytree(_TEMPLATE_REPO / "tests", tmp_path / "tests")
        return tmp_path / "tests"
    _build_base_repo(tmp_path)
    return tmp_path / "tests"


def _commit(root: Path, message: str) -> None:
    _git(root, "add", ".")
    _git(root, "commit", "-qm", message)


def test_1554_blocking_gate_only_checks_pr_test_changes(tmp_path: Path) -> None:
    tests = _repo(tmp_path)
    edited = tests / "test_edited.py"
    edited.write_text(OLD, encoding="utf-8")
    _commit(tmp_path, "another legacy test")
    _git(tmp_path, "switch", "-qc", "upstream")
    (tests / "test_x.py").write_text(
        OLD.replace("_old_private", "public_helper"), encoding="utf-8"
    )
    _commit(tmp_path, "upstream fixes legacy test")
    _git(tmp_path, "switch", "-qc", "pr-head", "upstream^")
    edited.write_text(
        OLD
        + "\n\ndef test_detected_tool(tool):\n"
        + '    assert tool in ["samtools", "bcftools"]\n',
        encoding="utf-8",
    )
    (tmp_path / "not_a_test.py").write_text(OLD, encoding="utf-8")
    _commit(tmp_path, "clean PR changes")

    flags = ("--github", "--check")
    clean = _smells(tmp_path, base="upstream", flags=flags)
    assert clean.returncode == 0
    assert "TS001" not in clean.stdout

    edited.write_text(
        OLD.replace('"public_helper"', '"_introduced_private"'), encoding="utf-8"
    )
    (tests / "test_new.py").write_text(OLD, encoding="utf-8")
    _commit(tmp_path, "PR introduces two findings")
    _git(tmp_path, "switch", "upstream")
    _git(tmp_path, "merge", "--no-ff", "--no-edit", "pr-head")

    blocked = _smells(tmp_path, base="HEAD^1", flags=flags)
    assert blocked.returncode == 1
    errors = [
        line for line in blocked.stdout.splitlines() if line.startswith("::error")
    ]
    assert len(errors) == 2
    assert "file=tests/test_edited.py,line=8,title=TS001::" in errors[0]
    assert "file=tests/test_new.py,line=7,title=TS001::" in errors[1]


def test_file_scope_keeps_renames_and_ignores_unselected_tests(tmp_path: Path) -> None:
    tests = _repo(tmp_path)
    _git(tmp_path, "mv", "tests/test_x.py", "tests/test_moved.py")
    (tests / "test_other.py").write_text(NEW, encoding="utf-8")

    moved = ("--check", "--", "tests/test_moved.py")
    assert _smells(tmp_path, flags=moved).returncode == 0

    (tests / "test_moved.py").write_text(
        OLD.replace('"public_helper"', '"_introduced_private"'), encoding="utf-8"
    )
    blocked = _smells(tmp_path, flags=moved)
    assert blocked.returncode == 1
    assert "TS001 patches private internal utils._introduced_private" in blocked.stdout
    assert "_old_private" not in blocked.stdout
    assert "test_other.py" not in blocked.stdout


@pytest.mark.parametrize(
    "contract_assert",
    [
        "    # contract: indexing preserves the BAM path\n"
        '    assert cmd == ["samtools", "index", "x.bam"]\n',
        "    assert cmd == [\n"
        "        # contract: indexing preserves the BAM path\n"
        '        "samtools", "index", "x.bam",\n'
        "    ]\n",
    ],
    ids=["before-assert", "inside-assert"],
)
def test_1554_removed_contract_exposes_only_its_surviving_assert(
    tmp_path: Path, contract_assert: str
) -> None:
    tests = _repo(tmp_path)
    signature = "def test_command(cmd):\n"
    legacy = '    assert cmd == ["samtools", "view", "x.bam"]\n'
    argv = signature + contract_assert + legacy
    (tests / "test_argv.py").write_text(argv, encoding="utf-8")
    (tests / "test_deleted.py").write_text(argv, encoding="utf-8")
    _commit(tmp_path, "legacy argv assertions")
    (tests / "test_argv.py").write_text(
        "".join(
            line for line in argv.splitlines(keepends=True) if "# contract:" not in line
        ),
        encoding="utf-8",
    )
    (tests / "test_deleted.py").write_text(signature + legacy, encoding="utf-8")

    blocked = _smells(tmp_path, flags=("--check",))

    assert blocked.returncode == 1
    findings = [line for line in blocked.stdout.splitlines() if ": TS002" in line]
    assert len(findings) == 1
    assert findings[0].startswith("tests/test_argv.py:2: TS002")


def test_reports_only_added_private_patches_and_argv_asserts(tmp_path: Path) -> None:
    tests = _repo(tmp_path)
    edited = OLD.replace('"public_helper"', '"_renamed_private"') + NEW
    (tests / "test_x.py").write_text(edited, encoding="utf-8")

    result = _smells(tmp_path)

    assert result.returncode == 0
    findings = [line for line in result.stdout.splitlines() if ": TS" in line]
    assert findings == [
        "tests/test_x.py:8: TS001 patches private internal utils._renamed_private",
        "tests/test_x.py:15: TS001 patches private internal utils._new_private",
        "tests/test_x.py:17: TS001 patches private internal "
        "wgsextract_cli.core.utils._dotted",
        "tests/test_x.py:18: TS002 asserts a whole tool argv",
        "tests/test_x.py:19: TS002 asserts a whole tool argv",
        "tests/test_x.py:21: TS002 asserts a whole tool argv",
    ]


def test_new_untracked_files_are_checked_and_broken_ones_skipped(
    tmp_path: Path,
) -> None:
    tests = _repo(tmp_path)
    (tests / "test_new.py").write_text(OLD, encoding="utf-8")
    (tests / "test_broken.py").write_text("def test_(:\n", encoding="utf-8")

    result = _smells(tmp_path)

    assert result.returncode == 0
    assert "tests/test_new.py:7: TS001" in result.stdout
    assert "tests/test_x.py" not in result.stdout
    assert "skipped tests/test_broken.py" in result.stdout


def test_1709_nested_tests_check_extended_tool_argv(tmp_path: Path) -> None:
    nested = _repo(tmp_path) / "nested" / "callers"
    nested.mkdir(parents=True)
    tracked = nested / "test_tracked.py"
    tracked.write_text("def test_caller(cmd):\n    assert cmd\n", encoding="utf-8")
    _commit(tmp_path, "add nested test")
    tracked.write_text(
        'def test_caller(cmd):\n    assert cmd == ["vep-rs", "--help"]\n',
        encoding="utf-8",
    )
    (nested / "test_untracked.py").write_text(
        'def test_caller(cmd):\n    assert cmd == ["/bin/bwa-mem3", "mem"]\n',
        encoding="utf-8",
    )

    result = _smells(tmp_path, flags=("--check",))

    assert result.returncode == 1
    assert "tests/nested/callers/test_tracked.py:2: TS002" in result.stdout
    assert "tests/nested/callers/test_untracked.py:2: TS002" in result.stdout


def test_non_ascii_test_paths_keep_their_own_findings(tmp_path: Path) -> None:
    tests = _repo(tmp_path)
    (tests / "test_é.py").write_text(OLD, encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, *("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "é"))
    (tests / "test_é.py").write_text(OLD + NEW, encoding="utf-8")
    (tests / "test_ü_new.py").write_text(OLD, encoding="utf-8")

    result = _smells(tmp_path)

    assert "tests/test_é.py:15: TS001" in result.stdout
    assert "tests/test_ü_new.py:7: TS001" in result.stdout
    assert "tests/test_x.py" not in result.stdout

    # A console that can't show the name still gets the finding (also exercises
    # the standalone script entry point under PYTHONUTF8=0 + ASCII stdio).
    result = _smells(tmp_path, encoding="ascii", in_process=False)
    assert result.returncode == 0
    assert "tests/test_\\xe9.py:15: TS001" in result.stdout


@pytest.mark.skipif(
    sys.platform != "linux", reason="needs a filesystem that allows non-UTF-8 names"
)
def test_a_non_utf8_test_path_is_still_checked(tmp_path: Path) -> None:
    tests = _repo(tmp_path)
    (tests / os.fsdecode(b"test_\xff.py")).write_text(OLD, encoding="utf-8")

    result = _smells(tmp_path)

    assert result.returncode == 0
    assert "tests/test_\\udcff.py:7: TS001" in result.stdout


def test_ts003_flags_wall_clock_thresholds_but_allows_scaling_ratios(
    tmp_path: Path,
) -> None:
    tests = _repo(tmp_path)
    (tests / "test_timing.py").write_text(
        "import time\n"
        "def test_bad():\n"
        "    t0 = time.perf_counter()\n"
        "    elapsed_ms = (time.perf_counter() - t0) * 1000\n"
        "    assert elapsed_ms < 50.0\n"
        "    assert time.monotonic() - t0 < 0.5\n"
        "def test_ok_scaling_and_contract():\n"
        "    t0 = time.perf_counter()\n"
        "    d1 = time.perf_counter() - t0\n"
        "    d4 = time.perf_counter() - t0\n"
        "    assert d4 <= d1 * 10\n"
        "    assert d1 < 1.0  # contract: deliberate timeout check\n",
        encoding="utf-8",
    )

    result = _smells(tmp_path, flags=("--check",))

    assert result.returncode == 1
    assert "tests/test_timing.py:5: TS003" in result.stdout
    assert "tests/test_timing.py:6: TS003" in result.stdout
    assert "tests/test_timing.py:11:" not in result.stdout
    assert "tests/test_timing.py:12:" not in result.stdout


def test_ts003_scopes_timer_taint_per_function_and_clears_on_reassignment(
    tmp_path: Path,
) -> None:
    """TS003 must not leak timer taint across functions/methods or past reassignment."""
    tests = _repo(tmp_path)
    (tests / "test_scoped.py").write_text(
        "import time\n"
        "def test_records_timer():\n"
        "    start = time.monotonic()\n"
        "    assert start > 0  # contract: positive monotonic clock\n"
        "def test_unrelated_same_name():\n"
        "    start = 1\n"
        "    assert start < 2\n"
        "class TestMethods:\n"
        "    def test_first(self):\n"
        "        start = time.perf_counter()\n"
        "        _ = start\n"
        "    def test_second(self):\n"
        "        start = 1\n"
        "        assert start < 2\n"
        "def test_reassigned_clears_taint():\n"
        "    start = time.monotonic()\n"
        "    _ = start\n"
        "    start = 1\n"
        "    assert start < 2\n"
        "    start = time.monotonic()\n"
        "    assert start < 2\n"
        "def test_tuple_unpacking_only_taints_timer_element():\n"
        "    start, count = time.monotonic(), 1\n"
        "    assert count < 2\n"
        "    assert start < 2\n",
        encoding="utf-8",
    )

    result = _smells(tmp_path, flags=("--check",))

    assert result.returncode == 1
    findings = [line for line in result.stdout.splitlines() if ": TS003" in line]
    assert findings == [
        "tests/test_scoped.py:21: TS003 asserts wall-clock elapsed time against a fixed threshold",
        "tests/test_scoped.py:25: TS003 asserts wall-clock elapsed time against a fixed threshold",
    ]


def _ts003_lines(tmp_path: Path, source: str) -> list[int]:
    path = tmp_path / "test_x.py"
    path.write_text(source, encoding="utf-8")
    return [
        line
        for line, code, _ in test_smells_script.smells(path, None)
        if code == "TS003"
    ]


@pytest.mark.parametrize("loop", ["for _ in range(3)", "while pending()"])
def test_3156_loop_else_sees_timers_set_in_the_loop(tmp_path: Path, loop: str) -> None:
    source = (
        "import time\n"
        "def test_loop():\n"
        "    start = time.time()\n"
        f"    {loop}:\n"
        "        elapsed = time.time() - start\n"
        "    else:\n"
        "        assert elapsed < 5\n"
    )
    assert _ts003_lines(tmp_path, source) == [7]


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [("0", [8]), ("_ if ready()", [8]), ("_", []), ("0 | _", []), ("other", [])],
)
def test_3156_match_keeps_timer_taint_when_no_case_may_run(
    tmp_path: Path, pattern: str, expected: list[int]
) -> None:
    source = (
        "import time\n"
        "def test_match(value):\n"
        "    start = time.time()\n"
        "    elapsed = time.time() - start\n"
        "    match value:\n"
        f"        case {pattern}:\n"
        "            elapsed = 0\n"
        "    assert elapsed < 5\n"
    )
    assert _ts003_lines(tmp_path, source) == expected


def test_3156_contract_text_in_a_string_is_not_an_exemption(tmp_path: Path) -> None:
    source = (
        "import time\n"
        "def test_strings():\n"
        "    start = time.time()\n"
        '    assert time.time() - start < 5, "# contract: x"\n'
        '    note = """\n'
        '    # contract: x"""\n'
        "    assert time.time() - start < 5\n"
        "    assert time.time() - start < 5  # noqa # contract: deadline\n"
        "    # contract: deadline\n"
        "    assert time.time() - start < 5\n"
    )
    assert _ts003_lines(tmp_path, source) == [4, 7]
