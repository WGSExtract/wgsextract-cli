"""Focused ci required regressions."""

from __future__ import annotations

import functools
import io
import json
import os
import re
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.pr_checks_ready import checks_ready
from tests.test_ci_changes import (
    LINUX_BASH as LINUX_BASH,
)
from tests.test_ci_changes import (
    workflow_shell as workflow_shell,
)

CI_POLICY = True

_PY_HEREDOC_RE = re.compile(r"\Apython3 - <<'PY'\n(.*)\nPY\n?\Z", re.DOTALL)


@functools.cache
def _cached_workflow_shell(step_name: str) -> str:
    return workflow_shell(step_name)


@functools.cache
def _compiled_python_heredoc(step_name: str) -> object | None:
    script = _cached_workflow_shell(step_name)
    match = _PY_HEREDOC_RE.match(script)
    if match is None:
        return None
    return compile(match.group(1), f"<workflow:{step_name}>", "exec")


def _run_required_step(
    env_vars: dict[str, str], *, via_bash: bool = False
) -> subprocess.CompletedProcess[str]:
    step = "Require routing and every selected required job to pass"
    code = None if via_bash else _compiled_python_heredoc(step)
    if code is None:
        return subprocess.run(
            ["bash", "-c", _cached_workflow_shell(step)],
            env={**os.environ, **env_vars},
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    stdout = io.StringIO()
    stderr = io.StringIO()
    returncode = 0
    with (
        patch.dict(os.environ, env_vars, clear=False),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        try:
            exec(code, {"__name__": "__main__"})
        except SystemExit as exc:
            if exc.code is None:
                returncode = 0
            elif isinstance(exc.code, int):
                returncode = exc.code
            else:
                stderr.write(f"{exc.code}\n")
                returncode = 1
    return subprocess.CompletedProcess(
        ["python3", "-"], returncode, stdout.getvalue(), stderr.getvalue()
    )


@LINUX_BASH
@pytest.mark.parametrize("failures", [2, 3])
def test_2068_queued_pr_metadata_retries_and_fails_closed(
    tmp_path: Path, failures: int
) -> None:
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "merge_group": {
                    "head_ref": "refs/heads/gh-readonly-queue/main/pr-27-test"
                }
            }
        ),
        encoding="utf-8",
    )
    remaining = tmp_path / "remaining"
    remaining.write_text(str(failures), encoding="utf-8")
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'if [ "${1:-}" != "api" ] || [ $# -lt 2 ]; then\n'
        '    echo "unexpected gh args: $*" >&2\n'
        "    exit 2\n"
        "fi\n"
        'if [ "$2" != "repos/example/repo/pulls/27" ]; then\n'
        '    echo "unexpected gh endpoint: $2" >&2\n'
        "    exit 2\n"
        "fi\n"
        "shift 2\n"
        "jq_seen=0\n"
        "while [ $# -gt 0 ]; do\n"
        '    case "$1" in\n'
        "        --jq)\n"
        '            if [ "$jq_seen" -ne 0 ] || [ $# -lt 2 ]; then\n'
        '                echo "unexpected --jq usage" >&2\n'
        "                exit 2\n"
        "            fi\n"
        '            case "$2" in\n'
        '                ""|-*)\n'
        '                    echo "invalid value for --jq: $2" >&2\n'
        "                    exit 2\n"
        "                    ;;\n"
        "            esac\n"
        "            jq_seen=1\n"
        "            shift 2\n"
        "            ;;\n"
        "        *)\n"
        '            echo "unknown gh flag: $1" >&2\n'
        "            exit 2\n"
        "            ;;\n"
        "    esac\n"
        "done\n"
        'if [ "$jq_seen" -ne 1 ]; then\n'
        '    echo "missing required --jq argument" >&2\n'
        "    exit 2\n"
        "fi\n"
        "remaining=$(cat remaining)\n"
        'if [ "$remaining" -gt 0 ]; then\n'
        '    printf "%s\\n" "$((remaining - 1))" > remaining\n'
        "    exit 1\n"
        "fi\n"
        'printf \'%s\\n\' \'{"number":27,"user":{"login":"theontho"},"labels":[]}\'\n',
        encoding="utf-8",
    )
    gh.chmod(0o755)
    sleep_bin = tmp_path / "sleep"
    sleep_bin.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "if [ $# -ne 1 ]; then\n"
        '    echo "unexpected sleep args: $*" >&2\n'
        "    exit 2\n"
        "fi\n"
        'case "$1" in\n'
        '    -*|""|*[!0-9.]*)\n'
        '        echo "unknown sleep arg: $1" >&2\n'
        "        exit 2\n"
        "        ;;\n"
        "esac\n"
        'printf "%s\\n" "$1" >> sleeps.log\n',
        encoding="utf-8",
    )
    sleep_bin.chmod(0o755)
    result = subprocess.run(
        ["bash", "-ec", _cached_workflow_shell("Read PR metadata")],
        cwd=tmp_path,
        env=dict(
            os.environ,
            PATH=os.pathsep.join(
                (str(tmp_path), str(Path(sys.executable).parent), os.environ["PATH"])
            ),
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
            GITHUB_EVENT_NAME="merge_group",
            GITHUB_EVENT_PATH=str(event),
            GITHUB_REPOSITORY="example/repo",
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert (tmp_path / "sleeps.log").read_text(encoding="utf-8").splitlines() == [
        "1",
        "2",
    ]
    if failures == 2:
        assert result.returncode == 0, result.stderr
        assert (
            json.loads(
                (tmp_path / "out/pr-metadata/pr.json").read_text(encoding="utf-8")
            )["number"]
            == 27
        )
    else:
        assert result.returncode != 0
        assert "after three attempts" in result.stdout


@LINUX_BASH
@pytest.mark.parametrize(
    ("routing_result", "routed", "failed", "cancelled", "ready"),
    [
        ("success", "", "false", "false", False),
        ("failure", "true", "true", "false", False),
        ("success", "true", "true", "false", False),
        ("success", "true", "false", "true", False),
        ("success", "true", "false", "false", True),
    ],
)
def test_802_ready_gate_fails_for_missing_routing_or_failed_selected_checks(
    routing_result: str, routed: str, failed: str, cancelled: str, ready: bool
) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            _cached_workflow_shell(
                "Require complete routing and successful selected checks"
            ),
        ],
        env={
            **os.environ,
            "ROUTING_RESULT": routing_result,
            "ROUTED": routed,
            "CHECKS_FAILED": failed,
            "CHECKS_CANCELLED": cancelled,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert (result.returncode == 0) is ready


@LINUX_BASH
@pytest.mark.parametrize(
    ("routing_result", "routed", "lint_result", "ready"),
    [
        ("success", "true", "success", True),
        ("success", "", "success", False),
        ("failure", "true", "success", False),
        ("success", "true", "failure", False),
        ("success", "true", "cancelled", False),
    ],
)
def test_802_queue_required_summary_accepts_its_small_matrix_but_not_missing_routing(
    routing_result: str, routed: str, lint_result: str, ready: bool
) -> None:
    needs = {
        "changes": {"result": routing_result},
        "ubuntu-lint": {"result": lint_result},
        "ubuntu": {"result": "skipped"},
        "gitleaks": {"result": "success"},
        "ready-gate": {"result": "skipped"},
        **{
            job: {"result": "skipped"}
            for job in ("docs", "python-lint", "native-smoke", "pages")
        },
    }
    result = _run_required_step(
        {
            "NEEDS_RESULTS": json.dumps(
                {job: need["result"] for job, need in needs.items()}
            ),
            "ROUTED": routed,
            "EVENT_NAME": "merge_group",
            "QUEUE_RUNNERS": "[]",
        },
        via_bash=ready,
    )
    assert (result.returncode == 0) is ready


@LINUX_BASH
@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", "success"])
def test_1045_queue_required_rejects_failed_or_skipped_routed_smoke(
    conclusion: str,
) -> None:
    needs = {
        "changes": {"result": "success"},
        "ubuntu-lint": {"result": "success"},
        "ubuntu": {"result": "skipped"},
        "queue-smoke": {"result": conclusion},
        "ready-gate": {"result": "skipped"},
    }
    result = _run_required_step(
        {
            "NEEDS_RESULTS": json.dumps(
                {job: need["result"] for job, need in needs.items()}
            ),
            "ROUTED": "true",
            "EVENT_NAME": "merge_group",
            "QUEUE_RUNNERS": '["ubuntu-latest","windows-latest"]',
        }
    )
    assert (result.returncode == 0) is (conclusion == "success")


@LINUX_BASH
@pytest.mark.parametrize(
    ("windows_result", "ready"),
    [("failure", False), ("cancelled", False), ("success", True), ("skipped", True)],
)
def test_949_required_consumes_area_verdict_for_windows_failure_or_certified_skip(
    windows_result: str, ready: bool
) -> None:
    area = subprocess.run(
        [
            "bash",
            "-c",
            _cached_workflow_shell(
                "Require complete routing and successful selected checks"
            ),
        ],
        env={
            **os.environ,
            "ROUTING_RESULT": "success",
            "ROUTED": "true",
            "CHECKS_FAILED": str(windows_result == "failure").lower(),
            "CHECKS_CANCELLED": str(windows_result == "cancelled").lower(),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    needs = {
        "changes": {"result": "success"},
        "ubuntu": {"result": "success"},
        "gitleaks": {"result": "success"},
        "ready-gate": {"result": "success" if area.returncode == 0 else "failure"},
    }
    required = _run_required_step(
        {
            "NEEDS_RESULTS": json.dumps(
                {job: need["result"] for job, need in needs.items()}
            ),
            "ROUTED": "true",
            "EVENT_NAME": "pull_request",
            "BUGFIX_RED_GREEN": "false",
        }
    )
    assert (required.returncode == 0) is ready
    if not ready:
        assert "ready-gate" in required.stderr


@LINUX_BASH
def test_949_pr_required_rejects_a_skipped_area_gate() -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            _cached_workflow_shell(
                "Require routing and every selected required job to pass"
            ),
        ],
        env={
            **os.environ,
            "NEEDS_RESULTS": json.dumps(
                {"changes": "success", "ready-gate": "skipped"}
            ),
            "ROUTED": "true",
            "EVENT_NAME": "pull_request",
            "BUGFIX_RED_GREEN": "false",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode != 0
    assert "ready-gate" in result.stderr


@LINUX_BASH
@pytest.mark.parametrize(
    ("event", "route", "replay", "expected"),
    [
        ("pull_request", "true", "success", True),
        ("pull_request", "true", "skipped", False),
        ("pull_request", "true", "failure", False),
        ("pull_request", "true", "cancelled", False),
        ("pull_request", "false", "skipped", True),
        ("pull_request", "", "skipped", False),
        ("merge_group", "", "skipped", True),
    ],
)
def test_2290_required_only_accepts_a_skip_when_bugfix_replay_is_not_routed(
    event: str, route: str, replay: str, expected: bool
) -> None:
    result = _run_required_step(
        {
            "NEEDS_RESULTS": json.dumps(
                {
                    "changes": "success",
                    "ready-gate": "success" if event == "pull_request" else "skipped",
                    "bugfix-red-green": replay,
                }
            ),
            "ROUTED": "true",
            "EVENT_NAME": event,
            "QUEUE_RUNNERS": "[]",
            "BUGFIX_RED_GREEN": route,
        }
    )
    assert (result.returncode == 0) is expected
    if not expected:
        assert "Required checks did not pass: bugfix-red-green" in result.stderr


def test_949_landing_uses_required_instead_of_a_separate_area_gate_check() -> None:
    checks = [
        {
            "name": name,
            "bucket": "pass",
            "workflow": "PR area checks",
            "link": f"https://github.com/owner/repo/actions/runs/10/job/{job}",
        }
        for job, name in enumerate(("changes", "required"), 100)
    ]
    assert checks_ready(checks, run_id=10)


@pytest.mark.parametrize("required_bucket", [None, "pending", "skipping", "pass"])
def test_802_enqueue_requires_the_passing_required_check_from_the_current_pr_run(
    required_bucket: str | None,
) -> None:
    checks = [
        {
            "name": name,
            "bucket": "pass",
            "workflow": "PR area checks",
            "link": f"https://github.com/owner/repo/actions/runs/10/job/{job}",
        }
        for job, name in enumerate(("changes", "Ready PR area checks"), 100)
    ]
    if required_bucket:
        checks.append(
            {
                "name": "required",
                "bucket": required_bucket,
                "workflow": "PR area checks",
                "link": "https://github.com/owner/repo/actions/runs/10/job/102",
            }
        )
    assert checks_ready(checks, run_id=10) is (required_bucket == "pass")


@pytest.mark.parametrize(
    ("workflow", "failed_run", "bucket", "ready"),
    [
        ("PR area checks", 10, "cancel", True),
        ("PR area checks", 10, "fail", True),
        ("PR area checks", 11, "cancel", False),
        ("PR area checks", 11, "fail", False),
        ("Secret Scan", 10, "cancel", False),
        ("Secret Scan", 10, "fail", False),
    ],
)
def test_802_cancelled_draft_checks_do_not_poison_the_selected_ready_run(
    workflow: str, failed_run: int, bucket: str, ready: bool
) -> None:
    checks = [
        {
            "name": name,
            "bucket": "pass",
            "workflow": "PR area checks",
            "link": f"https://github.com/owner/repo/actions/runs/11/job/{job}",
        }
        for job, name in enumerate(("changes", "required", "Ready PR area checks"), 110)
    ]
    checks.extend(
        [
            {
                "name": "Draft lint and fast tests${{ label suffix }}",
                "bucket": "skipping",
                "workflow": "PR area checks",
                "link": "https://github.com/owner/repo/actions/runs/11/job/113",
            },
            {
                "name": "Draft lint and fast tests",
                "bucket": bucket,
                "workflow": workflow,
                "link": f"https://github.com/owner/repo/actions/runs/{failed_run}/job/100",
            },
        ]
    )
    assert checks_ready(checks, run_id=11) is ready
