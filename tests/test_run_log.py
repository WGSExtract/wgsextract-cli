import argparse
import io
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from wgsextract_cli.cli.bootstrap import configure_logging
from wgsextract_cli.commands._extract_helpers import cleanup_files
from wgsextract_cli.commands.call.gatk_scatter import _run_worker
from wgsextract_cli.core import dependency_checks, run_log
from wgsextract_cli.core.run_log import RunLogError, run_logging
from wgsextract_cli.core.utils import WGSExtractError, run_command


def test_797_cli_console_recovers_after_redirected_stderr_is_closed(
    capsys, monkeypatch
):
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    with io.StringIO() as redirected, monkeypatch.context() as redirect:
        redirect.setattr(sys, "stderr", redirected)
        configure_logging()

    logging.warning("next command diagnostic")

    stderr = capsys.readouterr().err
    assert "next command diagnostic" in stderr
    assert "Logging error" not in stderr


def test_opt_in_log_preserves_stdout_quiet_and_provenance(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.setattr(
        dependency_checks, "get_tool_version", lambda tool: "test-version"
    )
    path = tmp_path / "run.log"
    args = argparse.Namespace(log_file=str(path), log_dir=None, ref=None)
    old_handlers = logging.getLogger().handlers[:]
    old_level = logging.getLogger().level
    try:
        configure_logging(quiet=True)
        with run_logging(args, ["inspect", "--log-file", str(path)]):
            assert (
                json.loads(
                    (tmp_path / "run.log.provenance.json").read_text(encoding="utf-8")
                )["status"]
                == "running"
            )
            logging.info("diagnostic only in file")
            result = run_command(
                [sys.executable, "-c", "print('data')"], capture_output=True
            )
        assert result.stdout == "data\n"
        assert "diagnostic only in file" not in capsys.readouterr().err
        assert "diagnostic only in file" in path.read_text(encoding="utf-8")
        metadata = json.loads(
            (tmp_path / "run.log.provenance.json").read_text(encoding="utf-8")
        )
        assert metadata["status"] == "success"
        assert metadata["commands"][0][0] == sys.executable
        assert metadata["tool_versions"]
        assert metadata["argv"][:1] == ["inspect"]
    finally:
        logging.getLogger().handlers = old_handlers
        logging.getLogger().setLevel(old_level)


def test_failed_run_retains_failure_log_and_cannot_truncate_old_run(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(dependency_checks, "get_tool_version", lambda tool: None)
    path = tmp_path / "run.log"
    args = argparse.Namespace(log_file=str(path), log_dir=None, ref=None)
    with pytest.raises(RuntimeError, match="failed"):
        with run_logging(args, ["align"]):
            logging.error("failure diagnostic")
            raise RuntimeError("failed")
    before = path.read_bytes()
    assert (
        json.loads((tmp_path / "run.log.provenance.json").read_text(encoding="utf-8"))[
            "status"
        ]
        == "failed"
    )
    with pytest.raises(RunLogError):
        with run_logging(args, ["align"]):
            pass
    assert path.read_bytes() == before


def test_log_directory_generates_unique_runs_and_rejects_output_collision(tmp_path):
    args = argparse.Namespace(log_file=None, log_dir=str(tmp_path), ref=None)
    for _ in range(2):
        with run_logging(args, ["info"]):
            pass
    assert len(list(tmp_path.glob("*.log"))) == 2
    collision = tmp_path / "collision.log"
    args.log_file = str(collision)
    with pytest.raises(WGSExtractError, match="collides"):
        with run_logging(args, ["align"]):
            with cleanup_files(on_failure=[collision]):
                run_command([sys.executable, "-c", "print('unused')", str(collision)])
    assert "unused" not in collision.read_text(encoding="utf-8")


def test_generated_log_name_and_provenance_share_start_across_second_boundary(
    tmp_path: Path,
) -> None:
    start = datetime.fromisoformat("2026-04-12T00:00:00.999999+00:00")
    later = datetime.fromisoformat("2026-04-12T00:00:01+00:00")
    args = argparse.Namespace(log_dir=str(tmp_path))
    with patch.object(run_log, "datetime") as clock:
        clock.now.side_effect = [start, later, later]
        with run_logging(args, ["inspect"]):
            (log,) = tmp_path.glob("run-*.log")
            sidecar = Path(f"{log}.provenance.json")
            running = json.loads(sidecar.read_text(encoding="utf-8"))
    finished = json.loads(sidecar.read_text(encoding="utf-8"))
    assert log.name.startswith("run-20260412T000000-")
    assert running["started_at"] == finished["started_at"] == start.isoformat()
    assert finished["finished_at"] == later.isoformat()


def test_log_directory_can_be_writable_but_not_listable(tmp_path, monkeypatch):
    args = argparse.Namespace(log_file=None, log_dir=str(tmp_path), ref=None)
    original = Path.iterdir

    def restricted(path):
        if path == tmp_path:
            raise PermissionError("listing denied")
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", restricted)
        with run_logging(args, ["info"]):
            logging.info("command ran")
    (log,) = tmp_path.glob("*.log")
    text = log.read_text(encoding="utf-8")
    assert "listing denied" in text and "command ran" in text
    metadata = Path(f"{log}.provenance.json").read_text(encoding="utf-8")
    assert json.loads(metadata)["status"] == "success"


def test_log_directory_keeps_only_the_newest_runs(tmp_path, monkeypatch):
    # PR #531: the desktop app turns log_dir on by default, so it must not grow forever.
    monkeypatch.setattr(run_log, "LOG_DIR_KEPT_RUNS", 3)
    old = [f"run-2020010{day}T000000-{'0' * 32}.log" for day in range(1, 5)]
    for name in old:
        (tmp_path / name).write_text("old", encoding="utf-8")
        (tmp_path / f"{name}.provenance.json").write_text("{}", encoding="utf-8")
    (tmp_path / "notes.log").write_text("the user's", encoding="utf-8")
    args = argparse.Namespace(log_file=None, log_dir=str(tmp_path), ref=None)
    with run_logging(args, ["info"]):
        pass
    logs = sorted(path.name for path in tmp_path.glob("run-*.log"))
    assert logs[:2] == old[-2:]
    assert len(logs) == 3
    assert sorted(path.name for path in tmp_path.glob("*.provenance.json")) == [
        f"{name}.provenance.json" for name in logs
    ]
    assert (tmp_path / "notes.log").read_text(encoding="utf-8") == "the user's"


def test_log_directory_keeps_an_older_run_still_writing_its_log(tmp_path, monkeypatch):
    # PR #531 review: pruning must not unlink the open log of a long run in another process.
    monkeypatch.setattr(run_log, "LOG_DIR_KEPT_RUNS", 1)
    running = tmp_path / f"run-20200101T000000-{'1' * 32}.log"
    running.write_text("still aligning", encoding="utf-8")
    Path(f"{running}.provenance.json").write_text(
        '{"status": "running"}', encoding="utf-8"
    )
    killed = tmp_path / f"run-20200102T000000-{'2' * 32}.log"
    killed.write_text("killed long ago", encoding="utf-8")
    Path(f"{killed}.provenance.json").write_text(
        '{"status": "running"}', encoding="utf-8"
    )
    os.utime(killed, (0, 0))
    args = argparse.Namespace(log_file=None, log_dir=str(tmp_path), ref=None)
    with run_logging(args, ["info"]):
        pass
    assert running.read_text(encoding="utf-8") == "still aligning"
    assert not killed.exists()
    assert len(list(tmp_path.glob("run-*.log"))) == 2


def test_gatk_worker_retains_tool_diagnostics_without_capturing_data(tmp_path):
    path = tmp_path / "gatk.log"
    args = argparse.Namespace(log_file=str(path), log_dir=None, ref=None)
    with run_logging(args, ["call", "small", "--caller", "gatk"]):
        _run_worker(
            [
                sys.executable,
                "-c",
                "import sys;sys.stderr.write('native kernel diagnostic\\n')",
            ],
            tmp_path / "shard.log",
            Event(),
        )
    assert "native kernel diagnostic" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("version", ["Unknown", "Available", "samtools 1.25"])
def test_2969_run_log_does_not_record_unknown_as_a_version(
    tmp_path, monkeypatch, version
):
    from wgsextract_cli.core.run_log import record_command

    monkeypatch.setattr(dependency_checks, "get_tool_version", lambda tool: version)
    path = tmp_path / "run.log"
    args = argparse.Namespace(log_file=str(path), log_dir=None, ref=None)
    with run_logging(args, ["inspect"]):
        record_command(["samtools", "--version"])
    metadata = json.loads(path.with_suffix(".log.provenance.json").read_text())
    assert metadata["tool_versions"] == {
        "samtools": version if version == "samtools 1.25" else None
    }


def test_run_log_keeps_starting_working_directory(tmp_path, monkeypatch):
    origin = tmp_path / "origin"
    origin.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(origin)
    path = tmp_path / "run.log"
    args = argparse.Namespace(log_file=str(path), log_dir=None, ref=None)
    with run_logging(args, ["workflow", "run", "--batch", "people.csv"]):
        running = json.loads(
            Path(f"{path}.provenance.json").read_text(encoding="utf-8")
        )
        assert running.get("working_directory") == str(origin)
        monkeypatch.chdir(other)
    assert json.loads(Path(f"{path}.provenance.json").read_text(encoding="utf-8")).get(
        "working_directory"
    ) == str(origin)
    assert str(origin) in path.read_text(encoding="utf-8")


def test_private_provenance_omits_working_directory(tmp_path):
    path = tmp_path / "private.log"
    args = argparse.Namespace(
        log_file=str(path),
        log_dir=None,
        ref=None,
        _private_provenance=True,
        _command="cohort summarize",
    )
    with run_logging(args, ["cohort", "summarize"]):
        assert (
            json.loads(Path(f"{path}.provenance.json").read_text(encoding="utf-8")).get(
                "working_directory"
            )
            is None
        )
    assert (
        json.loads(Path(f"{path}.provenance.json").read_text(encoding="utf-8")).get(
            "working_directory"
        )
        is None
    )
    assert "Run working directory:" not in path.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps the current directory open")
def test_run_log_records_null_when_working_directory_was_deleted(tmp_path):
    original = Path.cwd()
    gone = tmp_path / "gone"
    gone.mkdir()
    path = tmp_path / "run.log"
    try:
        os.chdir(gone)
        gone.rmdir()
        with pytest.raises(OSError):
            Path.cwd()
        with run_logging(
            argparse.Namespace(log_file=str(path), log_dir=None, ref=None), ["inspect"]
        ):
            metadata = json.loads(
                Path(f"{path}.provenance.json").read_text(encoding="utf-8")
            )
            assert metadata["working_directory"] is None
        assert (
            json.loads(Path(f"{path}.provenance.json").read_text(encoding="utf-8"))[
                "working_directory"
            ]
            is None
        )
    finally:
        os.chdir(original)
