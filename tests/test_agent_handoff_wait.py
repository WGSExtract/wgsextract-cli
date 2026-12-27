"""Waits are handed to the supervisor as one bounded, checkable command."""

import shlex
from pathlib import Path

import pytest

from scripts import agent_handoff_wait as handoff

REPO = handoff.REPOSITORY


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["run", "123"], f"exec agent-wait --timeout 2h run 123 -R {REPO}"),
        (
            ["pr-checks", "67", "--timeout", "90m"],
            f"exec agent-wait --timeout 90m pr 67 -R {REPO} --checks",
        ),
        (
            ["pr-merged", "67"],
            f"exec agent-wait --timeout 2h pr 67 -R {REPO} --state MERGED",
        ),
    ],
)
def test_wait_is_recorded_printed_and_accepted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    expected: str,
) -> None:
    issue = ["--issue", "45"]
    then = ["--then", "fix failures\nor report green"]
    assert handoff.main([*arguments, *issue, *then], root=tmp_path) == 0
    text = (tmp_path / "out/45/handoff.md").read_text(encoding="utf-8")
    assert text.splitlines() == [
        f"Wait handed to supervisor: `{expected}`",
        "",
        "Resume when it ends: fix failures or report green",
    ]
    assert text in capsys.readouterr().out
    assert handoff.main(["check", *issue], root=tmp_path) == 0


def test_a_new_wait_replaces_the_old_one_and_keeps_the_handoff(tmp_path: Path) -> None:
    path = tmp_path / "out/45/handoff.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "# Handoff\n\nWait handed to supervisor: none\n\nCommits: abc\n",
        encoding="utf-8",
    )
    for run in ("1", "2"):
        handoff.main(["run", run, "--issue", "45", "--then", "go on"], root=tmp_path)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Handoff\n") and "Commits: abc\n" in text
    assert text.count(handoff.WAIT) == text.count(handoff.THEN) == 1
    assert " run 2 " in text


def test_local_result_path_works_from_another_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    command = shlex.split(handoff.watch_command("file", "out/my result.json"))
    assert Path(command[-1]) == tmp_path.resolve() / "out/my result.json"


def test_remote_job_is_watched_on_its_host_not_polled_over_ssh() -> None:
    command = shlex.split(
        handoff.watch_command("file", "/data/my run/PASS", host="me@build-host")
    )
    assert command[:2] == ["exec", "ssh"]
    assert "ServerAliveInterval=30" in command
    host, remote = command[-2:]
    assert host == "me@build-host"
    assert shlex.split(remote)[1:] == [
        "exec",
        "agent-wait",
        "--timeout",
        "2h",
        "file",
        "/data/my run/PASS",
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        ["run", "123", "--host", "build-host", "--then", "x"],
        ["run", "latest", "--then", "x"],
        ["run", "123"],
        ["run", "123", "--then", "x", "--timeout", "0"],
        ["file", "out/PASS", "--host", "build-host", "--then", "x"],
        ["pid", "9", "--host", "-oProxyCommand=x", "--then", "x"],
        ["pid", "worker", "--then", "x"],
        ["launchd", "org.example.build", "--then", "x"],
        ["run", "123", "--then", "x", "--timeout", "31d"],
    ],
)
def test_unusable_waits_are_refused(tmp_path: Path, arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        handoff.main([*arguments, "--issue", "45"], root=tmp_path)
    assert error.value.code == 2
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Wait handed to supervisor: none\n", 0),
        ("Wait handed to supervisor: none.\n", 0),
        ("Waiting for CI\n", 1),
        ("Wait handed to supervisor: run 123\nResume when it ends: x\n", 1),
        (
            "Wait handed to supervisor: `gh run watch 123`\nResume when it ends: x\n",
            1,
        ),
        ("Wait handed to supervisor: `exec agent-wait --timeout 2h run 1`\n", 1),
        (
            "Wait handed to supervisor: `exec agent-wait --timeout 2h run 1`\n"
            "Resume when it ends:\n",
            1,
        ),
    ],
)
def test_check_rejects_a_handoff_the_supervisor_cannot_launch(
    tmp_path: Path, text: str, status: int
) -> None:
    assert _check(tmp_path, text) == status


def _check(tmp_path: Path, text: str) -> int:
    path = tmp_path / "out/45/handoff.md"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return handoff.main(["check", "--issue", "45"], root=tmp_path)


@pytest.mark.parametrize(
    ("command", "status"),
    [
        ("exec agent-wait --timeout 2h", 1),
        ("exec agent-wait --timeout 2h run", 1),
        ("exec agent-wait --timeout 2h run RUN_ID", 1),
        ("exec agent-wait --timeout 2h deploy 123", 1),
        ("exec agent-wait --timeout 2h run 123 && echo done", 1),
        ("exec agent-wait --timeout 2h pr 67 --state merged-ish", 1),
        ("exec agent-wait --timeout 0h run 123", 1),
        ("exec agent-wait run 123", 1),
        ("exec agent-wait --timeout 2h file 'out/PASS", 1),
        ("exec ssh build-host 'exec agent-wait --timeout 2h'", 1),
        ("exec ssh build-host 'echo agent-wait --timeout 2h run 1'", 1),
        ("exec agent-wait --timeout 90m --as watch --notify boss lease L12", 0),
        ("exec agent-wait --timeout 1.5h pr 67 --checks", 0),
        ("exec ssh -o BatchMode=yes me@host exec agent-wait --timeout 2h pid 9", 0),
        (handoff.watch_command("systemd", "job.service", host="build-host"), 0),
    ],
)
def test_check_reads_the_whole_watch_command(
    tmp_path: Path, command: str, status: int
) -> None:
    text = f"{handoff.WAIT} `{command}`\n{handoff.THEN} go on\n"
    assert _check(tmp_path, text) == status
