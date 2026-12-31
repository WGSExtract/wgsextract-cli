"""Ready admission control reads Actions state (#1373, merge-queue starvation)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import ci_admission, ci_capacity, ci_capacity_macos
from tests.ci_certify_helpers import build_tree
from wgsextract_cli.core.file_lock import build_lock

CI_POLICY = True

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_CHECKOUT_KEY = hashlib.sha256(str(Path(__file__).resolve()).encode()).hexdigest()[:12]
_KNOWN_SELECT_PATHS: tuple[tuple[str, ...], ...] = (
    (".github/workflows/ubuntu_ci.yml",),
    ("tests/test_mimalloc.py",),
    ("packaging/fastvep/recipe.yaml",),
    ("packaging/vep-rs/recipe.yaml",),
)


@pytest.fixture(scope="module", autouse=True)
def _share_select_tests_across_workers(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Run real select_tests once per pytest run and share exact results across workers."""
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_root = shared_basetemp_cache(
        tmp_path_factory, f"ci-capacity-select-{_CHECKOUT_KEY}"
    )
    cache_root.mkdir(parents=True, exist_ok=True)
    ready = cache_root / ".ready"
    real_select_tests = ci_capacity_macos.select_tests
    real_workflow_inventory = ci_capacity_macos.workflow_inventory
    default_workflow_dir = ci_capacity_macos.WORKFLOW_DIR
    cached_default_inventory: list[ci_capacity_macos.WorkflowInventory] = []
    mem: dict[str, list[str] | str] = {}

    def _cached_workflow_inventory(
        directory: Path = default_workflow_dir,
    ) -> ci_capacity_macos.WorkflowInventory:
        if directory != default_workflow_dir:
            return real_workflow_inventory(directory)
        if not cached_default_inventory:
            cached_default_inventory.append(real_workflow_inventory(directory))
        return cached_default_inventory[0]

    def _key(paths: list[str]) -> str:
        return json.dumps(paths, separators=(",", ":"))

    def _copy_result(value: list[str] | str) -> list[str] | str:
        return list(value) if isinstance(value, list) else value

    def _cached_select_tests(paths: list[str], **kwargs: Any) -> list[str] | str:
        if kwargs:
            return real_select_tests(paths, **kwargs)
        req_paths = list(paths)
        req_key = _key(req_paths)
        if req_key in mem:
            return _copy_result(mem[req_key])
        if ready.is_file():
            mem.update(json.loads(ready.read_text(encoding="utf-8")))
            if req_key in mem:
                return _copy_result(mem[req_key])
        with build_lock(str(cache_root / ".build.lock")):
            if ready.is_file():
                mem.update(json.loads(ready.read_text(encoding="utf-8")))
            if req_key not in mem:
                targets = [*_KNOWN_SELECT_PATHS, tuple(req_paths)]
                for item in targets:
                    item_list = list(item)
                    item_key = _key(item_list)
                    if item_key not in mem:
                        mem[item_key] = real_select_tests(item_list)
                tmp_ready = cache_root / f".ready.{os.getpid()}.tmp"
                tmp_ready.write_bytes(json.dumps(mem).encode("utf-8"))
                tmp_ready.replace(ready)
        return _copy_result(mem[req_key])

    with ExitStack() as stack:
        mp = pytest.MonkeyPatch()
        stack.callback(mp.undo)
        mp.setattr(ci_capacity_macos, "select_tests", _cached_select_tests)
        mp.setattr(ci_capacity_macos, "workflow_inventory", _cached_workflow_inventory)
        yield


@pytest.fixture(autouse=True)
def _isolate_admission_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_admission, "DEFAULT_LOG", tmp_path / "admission.jsonl")


REPO = "WGSExtract/wgsextract-cli"
PR_HEAD = "a" * 40
PR_BASE = "b" * 40


def run(
    run_id: int, event: str, title: str = "x", path: str = "", age_minutes: int = 1
) -> dict[str, Any]:
    created = datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
    return {
        "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "id": run_id,
        "event": event,
        "path": path or ".github/workflows/ubuntu_ci.yml",
        "display_title": title,
        "pull_requests": [{"number": run_id}] if event == "pull_request" else [],
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
    }


def area(run_id: int, state: str = "ready", age_minutes: int = 1) -> dict[str, Any]:
    return run(
        run_id,
        "pull_request",
        f"PR area checks / synchronize / {state}",
        ".github/workflows/pr_ci.yml",
        age_minutes,
    )


def jobs(*statuses: str) -> list[dict[str, Any]]:
    return [{"name": f"job{i}", "status": s} for i, s in enumerate(statuses)]


class FakeActions:
    """The gh api boundary: one canned run/job listing per poll."""

    def __init__(self, *snapshots: dict[str, Any]) -> None:
        self.snapshots = snapshots
        self.polls = 0
        self.pull_queries = 0
        self.calls: list[str] = []

    def __call__(self, path: str, *args: str) -> Any:
        self.calls.append(path)
        if path == "graphql" and "pullRequest(number:" in args[1]:
            self.pull_queries += 1
            endpoints = self.snapshots[0]["endpoints"]
            return {
                "data": {
                    "repository": {
                        f"n{number}": endpoints.get(f"graphql:{number}")
                        for number in re.findall(r"n(\d+): pullRequest", args[1])
                    }
                }
            }
        if path == "graphql":
            current = self.snapshots[min(self.polls, len(self.snapshots) - 1)]
            nodes = [pr for pr in current["pulls"] if "priority" in pr["labels"]]
            pulls = {"nodes": nodes, "pageInfo": {"hasNextPage": False}}
            return {"data": {"repository": {"pullRequests": pulls}}}
        if "status=queued" in path:
            self.polls += 1
        current = self.snapshots[max(0, min(self.polls, len(self.snapshots)) - 1)]
        if path in current["endpoints"]:
            return current["endpoints"][path]
        if "/pulls/" in path:
            return {
                "base": {"sha": PR_BASE, "ref": "main"},
                "head": {"sha": PR_HEAD, "repo": {"full_name": REPO}},
                "draft": True,
            }
        if "/compare/" in path:
            return {
                "files": [
                    {
                        "filename": ".github/workflows/ubuntu_ci.yml",
                        "status": "modified",
                    }
                ]
            }
        if "/jobs?" in path:
            run_id = int(path.split("/runs/")[1].split("/")[0])
            return {"jobs": current["jobs"].get(run_id, [])}
        status = path.split("status=")[1].split("&")[0]
        return {"workflow_runs": [r for r in current["runs"] if r["status"] == status]}


def snapshot(
    *entries: tuple[dict[str, Any], str, list[dict[str, Any]]],
    pulls: tuple[dict[str, Any], ...] = (),
    endpoints: dict[str, Any] | None = None,
) -> Any:
    return {
        "runs": [{**r, "status": status} for r, status, _ in entries],
        "jobs": {r["id"]: job_list for r, _, job_list in entries},
        "pulls": pulls,
        "endpoints": endpoints or {},
    }


def priority_pr(
    number: int,
    *,
    draft: bool = False,
    queue_state: str | None = None,
    head_repository: str = REPO,
    labels: tuple[str, ...] = ("priority",),
) -> dict[str, Any]:
    return {
        "number": number,
        "labels": labels,
        "isDraft": draft,
        "headRefName": "contributor/topic",
        "headRefOid": "a" * 40,
        "headRepository": {"nameWithOwner": head_repository},
        "mergeQueueEntry": {"state": queue_state} if queue_state else None,
    }


def invoke(
    fake: FakeActions, *args: str, capsys: Any
) -> tuple[int, dict[str, Any], str]:
    overrides = {arg.split("=", 1)[0] for arg in args}
    evidence_args = (
        []
        if overrides & {"--config", "--admission-log"}
        else ["--admission-log", str(ci_admission.DEFAULT_LOG)]
    )
    code = ci_capacity.main(["--repo", REPO, "--json", *evidence_args, *args], api=fake)
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


def test_1373_holds_ready_while_merge_group_job_waits_for_runner(capsys: Any) -> None:
    fake = FakeActions(
        snapshot(
            (
                run(1, "merge_group", "queue"),
                "in_progress",
                jobs("completed", "queued"),
            ),
            (area(2), "in_progress", jobs("in_progress")),
        )
    )
    code, report, _ = invoke(fake, capsys=capsys)
    assert code == ci_capacity.HOLD
    assert report["merge_group_queued"] == 1
    assert report["waiting_for_runner"] == {"merge_group": 1}
    assert [m["prs"] for m in report["ready_matrices"]] == [[2]]
    assert any("merge_group" in reason for reason in report["reasons"])
    assert all(
        call == "graphql" or call.startswith(f"repos/{REPO}/actions/")
        for call in fake.calls
    )


def test_1373_admits_with_six_active_ready_matrices_and_no_priority_pressure(
    capsys: Any,
) -> None:
    entries = [(area(n), "in_progress", jobs("in_progress")) for n in range(10, 16)]
    entries += [
        (area(20, "draft"), "in_progress", jobs("in_progress")),
        (run(21, "pull_request", "Other PR workflow"), "queued", jobs("queued")),
        # Ghost runs stuck "queued" with no jobs hold no runner.
        (area(22, age_minutes=11 * 24 * 60), "queued", []),
        (run(23, "merge_group", "queue"), "in_progress", jobs("in_progress")),
    ]
    code, report, _ = invoke(FakeActions(snapshot(*entries)), capsys=capsys)
    assert code == ci_capacity.OK
    assert [m["run"] for m in report["ready_matrices"]] == list(range(10, 16))
    assert report["merge_group_in_progress"] == 1
    assert report["waiting_for_runner"] == {"pull_request": 1}

    code, report, _ = invoke(
        FakeActions(snapshot(*entries)), "--max-ready", "5", capsys=capsys
    )
    assert code == ci_capacity.HOLD
    assert any("ready-PR matrices" in reason for reason in report["reasons"])


def test_1373_fresh_ready_run_counts_before_its_jobs_appear(capsys: Any) -> None:
    # Review: a just-admitted run lists no jobs yet; it must still use a slot.
    entries = [(area(n), "in_progress", jobs("in_progress")) for n in range(10, 16)]
    entries.append((area(30), "queued", []))
    code, report, _ = invoke(FakeActions(snapshot(*entries)), capsys=capsys)
    assert code == ci_capacity.HOLD
    assert 30 in [m["run"] for m in report["ready_matrices"]]


def test_priority_pr_bypasses_runner_and_matrix_pressure(capsys: Any) -> None:
    fake = FakeActions(
        snapshot(
            (run(2, "merge_group"), "queued", jobs("queued")),
            (area(3), "in_progress", jobs("in_progress")),
            pulls=(priority_pr(1, draft=True),),
        )
    )
    code, report, _ = invoke(fake, "--pr", "1", "--max-ready", "0", capsys=capsys)
    assert code == ci_capacity.OK
    assert report["priority_bypass"] == 1
    assert report["reasons"] == []


@pytest.mark.parametrize(
    ("status", "job_statuses", "expected"),
    [
        ("pending", [], ci_capacity.OK),
        ("queued", [], ci_capacity.OK),
        ("in_progress", ["in_progress"], ci_capacity.OK),
        ("in_progress", ["in_progress", "waiting"], ci_capacity.OK),
        ("in_progress", ["in_progress", "queued"], ci_capacity.HOLD),
    ],
)
def test_1373_priority_pr_only_blocks_while_a_job_waits_for_a_runner(
    status: str, job_statuses: list[str], expected: int, capsys: Any
) -> None:
    fake = FakeActions(
        snapshot((area(1), status, jobs(*job_statuses)), pulls=(priority_pr(1),))
    )
    code, report, _ = invoke(fake, "--pr", "2", capsys=capsys)
    assert code == expected
    assert report["priority_waiting"] == ([1] if expected == ci_capacity.HOLD else [])


def test_agent_yields_to_priority_fork_run_without_pr_metadata(capsys: Any) -> None:
    fork = "collaborator/wgsextract-cli"
    pull = priority_pr(1, head_repository=fork)
    run_without_pr = {
        **area(7),
        "pull_requests": [],
        "head_repository": {"full_name": fork},
        "head_sha": pull["headRefOid"],
        "head_branch": pull["headRefName"],
    }
    fake = FakeActions(
        snapshot((run_without_pr, "queued", jobs("queued")), pulls=(pull,)),
        snapshot(
            (
                {**run_without_pr, "head_repository": {"full_name": REPO}},
                "queued",
                jobs("queued"),
            ),
            pulls=(pull,),
        ),
    )
    code, report, err = invoke(fake, "--wait", "--interval", "0.01", capsys=capsys)
    assert code == ci_capacity.OK
    assert report["priority_ci"] == []
    assert "priority PR(s) #1" in err


@pytest.mark.parametrize(
    ("state", "group_jobs", "expected"),
    [
        ("QUEUED", [], ci_capacity.OK),
        ("AWAITING_CHECKS", ["in_progress"], ci_capacity.OK),
        ("AWAITING_CHECKS", ["queued"], ci_capacity.HOLD),
        ("MERGEABLE", ["queued"], ci_capacity.HOLD),
    ],
)
def test_1373_priority_queue_entry_only_blocks_for_waiting_merge_group_jobs(
    state: str, group_jobs: list[str], expected: int, capsys: Any
) -> None:
    entries = (
        [(run(2, "merge_group"), "in_progress", jobs(*group_jobs))]
        if group_jobs
        else []
    )
    fake = FakeActions(snapshot(*entries, pulls=(priority_pr(1, queue_state=state),)))
    code, report, _ = invoke(fake, "--pr", "2", capsys=capsys)
    assert code == expected
    assert report["merge_group_queued"] == group_jobs.count("queued")


def test_agent_yields_to_priority_standalone_gui_ci(capsys: Any) -> None:
    gui = run(1, "pull_request", "GUI CI", ".github/workflows/gui-ci.yml")
    fake = FakeActions(
        snapshot((gui, "queued", jobs("queued")), pulls=(priority_pr(1),))
    )
    code, report, _ = invoke(fake, capsys=capsys)
    assert code == ci_capacity.HOLD
    assert report["priority_ci"] == [1]
    assert report["ready_matrices"] == []


@pytest.mark.parametrize("companion_label", ["hands-off", "land-asap"])
def test_collaborator_action_labels_do_not_change_capacity_admission(
    companion_label: str, capsys: Any
) -> None:
    fake = FakeActions(
        snapshot(
            (area(1), "queued", jobs("queued")),
            (area(2), "queued", jobs("queued")),
            pulls=(
                priority_pr(1, labels=("priority", companion_label)),
                priority_pr(2, labels=(companion_label,)),
            ),
        )
    )
    code, report, _ = invoke(fake, "--pr", "1", capsys=capsys)
    assert code == ci_capacity.OK
    assert report["priority_bypass"] == 1

    code, report, _ = invoke(fake, "--pr", "2", capsys=capsys)
    assert code == ci_capacity.HOLD
    assert report["priority_ci"] == [1]


def test_agent_yields_to_priority_draft_ci_without_counting_a_ready_matrix(
    capsys: Any,
) -> None:
    fake = FakeActions(
        snapshot(
            (area(1, "draft"), "queued", jobs("queued")),
            (area(2, "draft"), "queued", jobs("queued")),
            pulls=(priority_pr(1, draft=True),),
        )
    )
    code, report, _ = invoke(fake, capsys=capsys)
    assert code == ci_capacity.HOLD
    assert report["priority_ci"] == [1]
    assert report["ready_matrices"] == []


def test_1373_wait_admits_once_the_merge_queue_starts(capsys: Any) -> None:
    busy = snapshot((run(1, "merge_group", "queue"), "queued", jobs("queued")))
    free = snapshot(
        (run(1, "merge_group", "queue"), "in_progress", jobs("in_progress"))
    )
    fake = FakeActions(busy, free)
    code, report, err = invoke(fake, "--wait", "--interval", "0.01", capsys=capsys)
    assert code == ci_capacity.OK
    assert report["merge_group_in_progress"] == 1
    assert fake.polls == 2
    assert "HOLD" in err


def test_1373_wait_polls_last_at_the_deadline_then_holds() -> None:
    now = [0.0]
    polls: list[float] = []
    delays: list[float] = []

    def check() -> ci_capacity.Capacity:
        polls.append(now[0])
        return ci_capacity.Capacity(max_ready=4, merge_group_queued=2)

    def sleep(delay: float) -> None:
        delays.append(delay)
        now[0] += delay

    result = ci_capacity.wait(
        check,
        timeout=1000,
        interval=60,
        max_interval=300,
        sleep=sleep,
        clock=lambda: now[0],
        log=lambda _: None,
    )
    assert not result.ok
    assert delays == [60, 120, 240, 300, 280]
    assert polls[-1] == 1000


def test_1373_api_failure_is_an_error_not_an_admission(capsys: Any) -> None:
    def broken(path: str, *args: str) -> Any:
        raise subprocess.CalledProcessError(1, ["gh", "api", path])

    assert ci_capacity.main(["--repo", REPO], api=broken) == ci_capacity.ERROR
    assert "Cannot read Actions capacity" in capsys.readouterr().err


def mac_jobs(*states: str) -> list[dict[str, Any]]:
    return [{**job, "labels": ["macos-26"]} for job in jobs(*states)]


def mac_route(
    certificate: str, *, path: str = "tests/test_mimalloc.py"
) -> dict[str, Any]:
    repo = f"repos/{REPO}"
    verifier = f"{repo}/contents/scripts/ci_certifications.py"
    return {
        f"{repo}/compare/{PR_BASE}...{PR_HEAD}?per_page=1": {
            "files": [{"filename": path, "status": "modified"}]
        },
        f"{verifier}?ref={PR_BASE}": {"sha": "trusted"},
        f"{verifier}?ref={PR_HEAD}": {"sha": "trusted"},
        f"{repo}/git/trees/{PR_BASE}?recursive=1": build_tree(),
        f"{repo}/git/trees/{PR_HEAD}?recursive=1": build_tree(),
        f"{repo}/commits/{PR_HEAD}/status?per_page=100": {"sha": PR_HEAD},
        f"{repo}/commits/{PR_HEAD}/statuses?per_page=100&page=1": [
            {
                "context": "local-ci/macos-arm64",
                "description": f"mini 19233 pytest 872s sha256:{'a' * 64}",
                "target_url": f"https://github.com/{REPO}/compare/{PR_BASE}...{PR_HEAD}",
                "state": certificate,
                "creator": {"login": "certifier"},
                "url": f"https://api.github.com/{repo}/statuses/{PR_HEAD}",
            }
        ],
        f"{repo}/collaborators/certifier/permission": {"permission": "write"},
    }


@pytest.mark.parametrize(
    ("route", "existing_states", "admitted"),
    [
        ("linux-only", ("in_progress", "in_progress", "queued"), True),
        ("pending", ("in_progress", "in_progress", "queued"), False),
        ("success", ("in_progress", "in_progress", "queued"), True),
        ("pending", ("in_progress",), True),
        ("priority", ("in_progress", "in_progress", "queued"), True),
    ],
)
def test_1929_mac_budget_uses_existing_and_unexpanded_jobs(
    route: str, existing_states: tuple[str, ...], admitted: bool, capsys: Any
) -> None:
    fake = FakeActions(
        snapshot(
            (area(3), "in_progress", mac_jobs(*existing_states)),
            (area(4), "queued", []),
            endpoints=mac_route(route) if route != "linux-only" else {},
            pulls=(priority_pr(2),) if route == "priority" else (),
        )
    )
    code, report, _ = invoke(fake, "--pr", "2", capsys=capsys)
    assert code == (ci_capacity.OK if admitted else ci_capacity.HOLD)
    if route == "priority":
        assert report["priority_bypass"] == 2
        assert report["macos"] is None
    elif route in {"success", "linux-only"}:
        # A writer's exact-head success keeps regular hosted CLI Mac out of
        # the forecast; a Linux-only route needs no certificate at all.
        assert not report["macos"]["candidate"]
    else:
        assert report["macos"]["fan_out_pending"] == 2
        if not admitted:
            assert "macOS runner budget" in report["reasons"][0]
            assert "2 pending fan-out" in report["reasons"][0]


def test_1929_manual_macos_dispatch_waits_for_routed_work(capsys: Any) -> None:
    fake = FakeActions(
        snapshot((area(4), "queued", [])),
        snapshot((area(4), "in_progress", mac_jobs("completed"))),
    )
    code, report, err = invoke(
        fake, "--dispatch-macos", "--wait", "--interval", "0.01", capsys=capsys
    )
    assert code == ci_capacity.OK
    assert report["macos"]["fan_out_pending"] == 0
    assert "dispatch waits for a gap" in err


@pytest.mark.parametrize("conclusion", ["skipped", "failure"])
def test_1929_terminal_area_macos_caller_releases_pending_slots(
    conclusion: str, capsys: Any
) -> None:
    check = FakeActions(
        snapshot(
            (
                area(4),
                "in_progress",
                [
                    {"name": "changes", "status": "completed", "conclusion": "success"},
                    {
                        "name": "macos",
                        "status": "completed",
                        "conclusion": conclusion,
                        "labels": [],
                    },
                    {"name": "windows / test-windows / all", "status": "in_progress"},
                ],
            )
        )
    )
    code, report, _ = invoke(check, "--dispatch-macos", capsys=capsys)
    assert code == ci_capacity.OK
    assert report["macos"]["fan_out_pending"] == 0


@pytest.mark.parametrize("bench_listed", [False, True])
def test_1929_aligner_bench_reserves_more_than_two_slots_until_expansion(
    bench_listed: bool, capsys: Any
) -> None:
    workflow = run(3, "workflow_dispatch", path=".github/workflows/aligner_bench.yml")
    labels = ["macos-26"]
    workflow_jobs = (
        [
            {"name": "build main", "status": "completed", "labels": labels},
            {"name": "bench macos-26 small", "status": "in_progress", "labels": labels},
        ]
        if bench_listed
        else [{"name": "build main", "status": "in_progress", "labels": labels}]
    )
    check = FakeActions(
        snapshot(
            (workflow, "in_progress", workflow_jobs), endpoints=mac_route("pending")
        )
    )
    code, report, _ = invoke(check, "--pr", "2", capsys=capsys)
    assert code == (ci_capacity.OK if bench_listed else ci_capacity.HOLD)
    pending = report["macos"]["fan_out_pending"]
    assert pending == 0 if bench_listed else pending >= 4


@pytest.mark.parametrize("build_skipped", [False, True])
def test_1929_install_lab_budgets_the_installer_and_two_app_jobs(
    build_skipped: bool, capsys: Any
) -> None:
    workflow = run(3, "workflow_dispatch", path=".github/workflows/install_lab.yml")
    workflow_jobs: list[dict[str, Any]] = [
        {"name": "macos", "status": "in_progress", "labels": ["macos-26"]},
        {"name": "app-source", "status": "in_progress"},
    ]
    if build_skipped:
        workflow_jobs[1].update(status="completed", conclusion="success")
        workflow_jobs.append(
            {"name": "app-build", "status": "completed", "conclusion": "skipped"}
        )
    check = FakeActions(
        snapshot(
            (workflow, "in_progress", workflow_jobs), endpoints=mac_route("pending")
        )
    )
    code, report, _ = invoke(check, "--pr", "2", capsys=capsys)
    assert code == (ci_capacity.OK if build_skipped else ci_capacity.HOLD)
    assert report["macos"]["fan_out_pending"] == (2 if build_skipped else 3)


@pytest.mark.parametrize(
    ("workflow", "title", "workflow_jobs"),
    [
        ("cli_smoke.yml", "CLI package and benchmark smoke (Linux and Windows)", []),
        (
            "glimpse2.yml",
            "glimpse2",
            [
                {
                    "name": "build-windows",
                    "status": "in_progress",
                    "labels": ["windows-latest"],
                },
                {
                    "name": "build-arm64",
                    "status": "completed",
                    "conclusion": "skipped",
                    "labels": [],
                },
            ],
        ),
    ],
)
def test_1929_dispatches_without_a_mac_branch_do_not_hold_the_pool(
    workflow: str, title: str, workflow_jobs: list[dict[str, Any]], capsys: Any
) -> None:
    dispatch = run(3, "workflow_dispatch", title, f".github/workflows/{workflow}")
    check = FakeActions(snapshot((dispatch, "in_progress", workflow_jobs)))
    code, report, _ = invoke(check, "--dispatch-macos", capsys=capsys)
    assert code == ci_capacity.OK
    assert report["macos"]["fan_out_pending"] == 0


def test_1929_release_reserves_mac_between_child_dispatches(capsys: Any) -> None:
    release = run(3, "workflow_dispatch", path=".github/workflows/release.yml")
    check = FakeActions(
        snapshot(
            (release, "in_progress", jobs("in_progress")),
            endpoints=mac_route("pending"),
        )
    )
    code, report, _ = invoke(check, "--pr", "2", capsys=capsys)
    assert code == ci_capacity.HOLD
    assert "release preflight" in report["reasons"][0]
    check = FakeActions(snapshot((release, "in_progress", jobs("in_progress"))))
    code, _, _ = invoke(check, "--pr", "2", capsys=capsys)
    assert code == ci_capacity.OK


def test_1929_standalone_mac_forecasts_follow_ready_workflow_path_filters() -> None:
    for workflow, (_, includes, excludes) in ci_capacity_macos.READY_MAC.items():
        path = Path(".github/workflows") / workflow
        events = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)[True]
        pr = events["pull_request"]
        assert "ready_for_review" in pr["types"], workflow
        assert set(pr["paths"]) == {
            *includes,
            "!**/*.md",
            *(f"!{p}" for p in excludes),
        }, workflow


@pytest.mark.parametrize(
    ("path", "eligible"),
    [
        (".github/actions/setup-pixi/action.yml", False),
        ("packaging/glimpse2-arm64/recipe.yaml", True),
    ],
)
def test_certified_build_only_releases_its_own_mac_slot(
    capsys: Any, path: str, eligible: bool
) -> None:
    endpoints = mac_route("success", path=path)
    endpoints[f"repos/{REPO}/git/trees/{PR_BASE}?recursive=1"] = build_tree()
    endpoints[f"repos/{REPO}/git/trees/{PR_HEAD}?recursive=1"] = build_tree(
        "" if eligible else ".github/actions"
    )
    statuses = endpoints[f"repos/{REPO}/commits/{PR_HEAD}/statuses?per_page=100&page=1"]
    statuses.append(
        {
            **statuses[0],
            "context": "local-ci/macos/glimpse2/build-arm64",
            "description": f"mini 45s sha256:log={'a' * 43} art={'b' * 43}",
        }
    )
    fake = FakeActions(snapshot(endpoints=endpoints))
    _, report, _ = invoke(fake, "--pr", "2", capsys=capsys)
    assert ("glimpse2.yml" not in report["macos"]["candidate"]) is eligible
    if not eligible:
        assert report["macos"]["candidate"]["mimalloc.yml"] == 1


@pytest.mark.parametrize(
    ("path", "expected_slots"),
    [
        ("packaging/windows/recipes/bwa/build.sh", 0),
        ("packaging/glimpse2/recipe.yaml", 0),
        ("packaging/glimpse2-arm64/recipe.yaml", 1),
        ("packaging/windows/upstream.yaml", 1),
    ],
)
def test_glimpse2_mac_forecast_requires_arm64_inputs(
    path: str, expected_slots: int, capsys: Any
) -> None:
    fake = FakeActions(snapshot(endpoints=mac_route("success", path=path)))
    code, report, _ = invoke(fake, "--pr", "2", capsys=capsys)
    assert code == ci_capacity.OK
    assert report["macos"]["candidate"].get("glimpse2.yml", 0) == expected_slots


@pytest.mark.parametrize(
    ("workflow", "recipe"), [("fastvep.yml", "fastvep"), ("vep_rs.yml", "vep-rs")]
)
def test_release_package_pr_forecasts_one_mac_slot(
    workflow: str, recipe: str, capsys: Any
) -> None:
    fake = FakeActions(
        snapshot(endpoints=mac_route("success", path=f"packaging/{recipe}/recipe.yaml"))
    )
    code, report, _ = invoke(fake, "--pr", "2", capsys=capsys)
    assert code == ci_capacity.OK
    assert report["macos"]["candidate"][workflow] == 1


@pytest.mark.parametrize("workflow", ["fastvep.yml", "vep_rs.yml"])
@pytest.mark.parametrize(
    ("event", "slots"), [("pull_request", 1), ("workflow_dispatch", 2)]
)
def test_release_package_pending_mac_slots(
    workflow: str, event: str, slots: int, capsys: Any
) -> None:
    package = run(3, event, path=f".github/workflows/{workflow}")
    fake = FakeActions(snapshot((package, "queued", [])))
    _, report, _ = invoke(fake, "--dispatch-macos", capsys=capsys)
    assert report["macos"]["fan_out_pending"] == slots


def test_1929_every_macos_workflow_has_a_pending_fan_out_rule() -> None:
    directory = Path(".github/workflows")
    calls: dict[str, set[str]] = {}
    mac_workflows: set[str] = set()
    prefix = "./.github/workflows/"
    for path in (*directory.glob("*.yml"), *directory.glob("*.yaml")):
        workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
        calls[path.name] = set()
        triggers = workflow.get(True, workflow.get("on"))
        dispatch = (
            (triggers.get("workflow_dispatch"), triggers.get("workflow_call"))
            if isinstance(triggers, dict)
            else ()
        )
        for job in workflow["jobs"].values():
            uses = job.get("uses", "")
            if uses.startswith(prefix):
                calls[path.name].add(uses.removeprefix(prefix))
            runners = (
                job.get("runs-on"),
                job.get("strategy", {}).get("matrix"),
                job.get("with") if uses.startswith(prefix) else None,
                *dispatch,
            )
            if re.search(r"\bmacos-[\w-]+", str(runners)):
                mac_workflows.add(path.name)
    while callers := {
        caller
        for caller, callees in calls.items()
        if caller not in mac_workflows and callees & mac_workflows
    }:
        mac_workflows.update(callers)

    macos = ci_capacity_macos
    covered = (
        macos.PENDING_MAC.keys() | {macos.RELEASE} | macos.PENDING_MAC_EXCLUSIONS.keys()
    )
    assert not (missing := mac_workflows - covered), (
        f"Add macOS pending rules or documented exclusions for {sorted(missing)}"
    )
    assert not (
        undetected := mac_workflows - macos.workflow_inventory(directory).mac_capable
    ), f"Runtime fallback cannot detect {sorted(undetected)}"


def test_3247_macos_aligner_promotion_exclusion_is_ubuntu_only(capsys: Any) -> None:
    name = "macos_aligner_promotion.yml"
    workflow = yaml.load(
        (ci_capacity_macos.WORKFLOW_DIR / name).read_text(encoding="utf-8"),
        Loader=_YAML_LOADER,
    )
    assert set(workflow["jobs"]) == {"validate", "publish"}
    for job in workflow["jobs"].values():
        assert job["runs-on"] == "ubuntu-latest"
        assert "uses" not in job, "The exclusion must not hide a reusable Mac path"

    inventory = ci_capacity_macos.workflow_inventory()
    # Artifact names still trigger the conservative scanner; do not weaken it.
    assert name in inventory.mac_capable
    assert name in ci_capacity_macos.PENDING_MAC_EXCLUSIONS
    assert not inventory.needs_fallback(name)
    dispatch = run(3, "workflow_dispatch", path=f".github/workflows/{name}")
    fake = FakeActions(snapshot((dispatch, "queued", [])))
    code, report, _ = invoke(fake, "--dispatch-macos", capsys=capsys)
    assert code == ci_capacity.OK
    assert report["macos"]["fan_out_pending"] == 0


def test_1929_mac_workflow_inventory_follows_nested_reusable_calls(
    tmp_path: Path,
) -> None:
    for name, body in {
        "root.yml": "uses: './.github/workflows/intermediate.yml'",
        "intermediate.yml": "uses: ./.github/workflows/native.yml",
        "native.yml": "runs-on: macos-26",
        "linux.yml": "runs-on: ubuntu-latest",
    }.items():
        (tmp_path / name).write_text(f"jobs:\n  check:\n    {body}\n", encoding="utf-8")
    inventory = ci_capacity_macos.workflow_inventory(tmp_path)
    assert inventory.needs_fallback("root.yml")
    assert not inventory.needs_fallback("linux.yml")


@pytest.mark.parametrize(
    ("workflow", "status", "mac_listed", "admitted"),
    [
        ("new-workflow.yml", "pending", False, False),
        ("new-workflow.yml", "in_progress", True, False),
        ("new-workflow.yml", "completed", True, True),
        ("ubuntu_ci.yml", "pending", False, True),
    ],
)
def test_1929_unlisted_workflow_reserves_one_slot_until_listing_or_completion(
    workflow: str, status: str, mac_listed: bool, admitted: bool, capsys: Any
) -> None:
    dispatch = run(
        3,
        "workflow_dispatch",
        path=f".github/workflows/{workflow}",
        age_minutes=90 if status == "pending" else 1,
    )
    listed = (
        mac_jobs("completed" if status == "completed" else "in_progress")
        if mac_listed
        else []
    )
    check = FakeActions(snapshot((dispatch, status, listed)))
    code, report, _ = invoke(check, "--dispatch-macos", capsys=capsys)
    assert code == (ci_capacity.OK if admitted else ci_capacity.HOLD)
    assert report["macos"]["fan_out_pending"] == int(not admitted and not mac_listed)
    assert report["macos"]["in_progress"] == int(not admitted and mac_listed)


def test_1929_late_certificate_does_not_release_an_active_area_reservation(
    capsys: Any,
) -> None:
    endpoints = mac_route("success")
    endpoints[f"repos/{REPO}/pulls/4"] = {
        "base": {"sha": PR_BASE, "ref": "main"},
        "head": {"sha": PR_HEAD, "repo": {"full_name": REPO}},
        "draft": False,
    }
    active_area = {**area(4), "head_sha": PR_HEAD}
    check = FakeActions(
        snapshot(
            (
                active_area,
                "in_progress",
                [{"name": "changes", "status": "completed", "conclusion": "success"}],
            ),
            endpoints=endpoints,
        )
    )
    code, report, _ = invoke(check, "--dispatch-macos", capsys=capsys)
    assert code == ci_capacity.HOLD
    assert report["macos"]["fan_out_pending"] == 2


@pytest.mark.parametrize("batched", [True, False])
def test_3112_fan_out_reads_all_ready_prs_in_one_query(
    capsys: Any, batched: bool
) -> None:
    """The report is the same if the query fails and PRs are read one by one."""
    # Recorded from this repository's PRs 551 and 2788, over REST and GraphQL.
    recorded = {
        551: (
            "01f751203272cfa64b8713aa6e6f900bb6080520",
            "e36830cf7497150a7f214814e35b1eda605d5bc2",
            "tests/test_table_writer.py",
        ),
        2788: (
            "913f7ed8358135a19abbc96a86ff7388d11479da",
            "fd486233ad279054fc1d89c19bd953766b536d30",
            "docs/usage.md",
        ),
    }
    endpoints: dict[str, Any] = {}
    for number, (base, head, path) in recorded.items():
        endpoints[f"repos/{REPO}/pulls/{number}"] = {
            "number": number,
            "draft": False,
            "base": {"ref": "main", "sha": base},
            "head": {"sha": head, "repo": {"full_name": REPO}},
        }
        endpoints[f"repos/{REPO}/compare/{base}...{head}?per_page=1"] = {
            "files": [
                {"filename": path, "status": "modified", "patch": "+portable change"}
            ]
        }
        if batched:
            endpoints[f"graphql:{number}"] = {
                "isDraft": False,
                "baseRefName": "main",
                "baseRefOid": base,
                "headRefOid": head,
            }
    changes = [{"name": "changes", "status": "completed", "conclusion": "success"}]
    check = FakeActions(
        snapshot(
            *(
                (
                    {
                        **area(number),
                        "head_sha": head,
                        "pull_requests": [{"number": number}],
                    },
                    "in_progress",
                    changes,
                )
                for number, (_, head, _) in recorded.items()
            ),
            endpoints=endpoints,
        )
    )
    code, report, _ = invoke(check, "--dispatch-macos", capsys=capsys)
    assert code == ci_capacity.OK
    # Portable test and documentation edits no longer reserve a Mac.
    assert report["macos"]["fan_out_pending"] == 0
    single = [path for path in check.calls if "/pulls/" in path]
    assert (check.pull_queries, len(single)) == (1, 0 if batched else 2)


def test_2848_wait_does_not_touch_operator_configured_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    operator_log = tmp_path / "operator" / "shared.jsonl"
    operator_log.parent.mkdir()
    operator_log.write_text("operator evidence\n")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "config.toml").write_text(
        f"[ci_admission]\nlog = {json.dumps(str(operator_log))}\n"
    )
    monkeypatch.chdir(checkout)

    code, _, _ = invoke(
        FakeActions(snapshot()), "--wait", "--timeout", "0", capsys=capsys
    )

    assert code == ci_capacity.OK
    assert operator_log.read_text() == "operator evidence\n"
    assert ci_admission.DEFAULT_LOG.is_file()


@pytest.mark.parametrize("admitted", [True, False])
def test_2848_wait_records_request_and_terminal_timestamp(
    tmp_path: Path, capsys: Any, admitted: bool
) -> None:
    path = tmp_path / "evidence.jsonl"
    fake = FakeActions(
        snapshot()
        if admitted
        else snapshot((run(1, "merge_group"), "queued", jobs("queued")))
    )
    code, _, err = invoke(
        fake,
        "--wait",
        "--pr",
        "4",
        "--timeout",
        "0",
        "--admission-log",
        str(path),
        capsys=capsys,
    )
    request, terminal = [json.loads(line) for line in path.read_text().splitlines()]
    outcome = "admitted" if admitted else "timeout"
    assert code == (ci_capacity.OK if admitted else ci_capacity.HOLD)
    assert request["outcome"] == "requested"
    assert request["request_id"] == terminal["request_id"]
    assert request["request_id"] in err
    assert terminal["outcome"] == outcome
    assert terminal["repository"] == REPO
    assert terminal["pr"] == 4
    assert terminal["head_sha"] == PR_HEAD
    assert terminal["mode"] == "ready"
    assert ci_admission.utc(terminal[f"{outcome}_at"]) >= ci_admission.utc(
        request["requested_at"]
    )
    assert terminal["elapsed_seconds"] >= 0


def test_2848_wait_retries_head_lookup_and_retains_success(
    capsys: Any,
) -> None:
    class FlakyHead(FakeActions):
        head_attempts = 0

        def __call__(self, path: str, *args: str) -> Any:
            if path == f"repos/{REPO}/pulls/4":
                self.head_attempts += 1
                if self.head_attempts == 1:
                    raise ValueError("temporary PR head lookup failure")
            return super().__call__(path, *args)

    fake = FlakyHead(
        snapshot((run(1, "merge_group"), "queued", jobs("queued"))),
        snapshot(),
    )
    code, _, err = invoke(
        fake,
        "--wait",
        "--pr",
        "4",
        "--macos-slots",
        "0",
        "--interval",
        "0.01",
        "--timeout",
        "10",
        capsys=capsys,
    )
    assert code == ci_capacity.OK
    assert fake.head_attempts == 2
    assert fake.polls == 2
    assert "temporary PR head lookup failure" in err
    terminal = json.loads(ci_admission.DEFAULT_LOG.read_text().splitlines()[-1])
    assert terminal["head_sha"] == PR_HEAD
    assert terminal["outcome"] == "admitted"


def test_2848_request_is_persisted_before_first_api_call(
    tmp_path: Path, capsys: Any
) -> None:
    path = tmp_path / "evidence.jsonl"

    def broken(path_requested: str, *args: str) -> Any:
        event = json.loads(path.read_text())
        assert event["outcome"] == "requested"
        raise ValueError("API unavailable")

    assert (
        ci_capacity.main(
            ["--repo", REPO, "--wait", "--timeout", "0", "--admission-log", str(path)],
            api=broken,
        )
        == ci_capacity.ERROR
    )
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert events[-1]["outcome"] == "error"
    assert "error_at" in events[-1]
    assert "API unavailable" in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--timeout", "--interval", "--max-interval"])
@pytest.mark.parametrize("value", ["nan", "inf"])
def test_nonfinite_wait_arguments(flag, value):
    from scripts import ci_capacity

    with pytest.raises(SystemExit) as error:
        ci_capacity.main(["--repo", "owner/repo", f"{flag}={value}"], api=lambda _: {})
    assert error.value.code == 2


def test_repository_lookup_is_bounded(monkeypatch, tmp_path):
    import subprocess

    from scripts import ci_capacity

    seen = []

    def stalled(*args, **kwargs):
        seen.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(args[0], 1)

    monkeypatch.setattr(ci_capacity.subprocess, "check_output", stalled)
    assert (
        ci_capacity.main(
            ["--wait", "--timeout", "60", "--admission-log", str(tmp_path / "log")]
        )
        == ci_capacity.ERROR
    )
    assert seen and 0 < seen[0] <= 60


def test_zero_wait_allows_one_repository_lookup(monkeypatch, tmp_path):
    import subprocess

    from scripts import ci_capacity

    def lookup(*args, **kwargs):
        if kwargs.get("timeout", 0) <= 0:
            raise subprocess.TimeoutExpired(args[0], 0)
        return '{"nameWithOwner": "owner/repo"}'

    monkeypatch.setattr(ci_capacity.subprocess, "check_output", lookup)
    measured = []

    class Capacity:
        ok = True

        def summary(self):
            return "OK"

    monkeypatch.setattr(
        ci_capacity,
        "measure",
        lambda *args, **kwargs: measured.append(True) or Capacity(),
    )
    assert (
        ci_capacity.main(
            ["--wait", "--timeout", "0", "--admission-log", str(tmp_path / "log")]
        )
        == 0
    )
    assert measured == [True]


@pytest.mark.parametrize("workflow", ["warm_daemon_cache.yml"])
def test_main_cache_warmers_reserve_pending_macos_slot(
    workflow: str, capsys: Any
) -> None:
    warmer = run(3, "push", path=f".github/workflows/{workflow}")
    fake = FakeActions(snapshot((warmer, "queued", [])))
    code, report, _ = invoke(fake, "--dispatch-macos", capsys=capsys)
    assert code == ci_capacity.HOLD
    assert report["macos"]["fan_out_pending"] == 1


@pytest.mark.parametrize(
    ("path", "patch", "expected"),
    [
        ("tests/test_table_writer.py", None, True),
        ("tests/test_table_writer.py", "+portable change", False),
        ("tests/test_table_writer.py", '+if sys.platform == "darwin":', True),
        ("docs/usage.md", None, False),
        ("docs/usage.md", "+darwin macos", False),
    ],
)
def test_mac_forecast_missing_patch_fails_open_except_markdown(
    path: str, patch: str | None, expected: bool
) -> None:
    endpoints = mac_route("pending", path=path)
    file = endpoints[f"repos/{REPO}/compare/{PR_BASE}...{PR_HEAD}?per_page=1"]["files"][
        0
    ]
    if patch is not None:
        file["patch"] = patch
    if path.endswith(".md"):
        endpoints[f"repos/{REPO}/compare/{PR_BASE}...{PR_HEAD}?per_page=1"][
            "files"
        ].append(
            {
                "filename": "tests/test_table_writer.py",
                "status": "modified",
                "patch": "+portable change",
            }
        )
    pull = {"base": {"sha": PR_BASE, "ref": "main"}, "head": {"sha": PR_HEAD}}
    result = ci_capacity_macos.forecast(
        REPO, pull, endpoints.__getitem__, check_certificate=False
    )
    assert bool(result.get(ci_capacity_macos.AREA)) is expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [("tests/test_table_writer.py", True), ("docs/usage.md", False)],
)
def test_mac_forecast_removed_file_retains_demand_from_operator_checkout(
    path: str, expected: bool
) -> None:
    assert Path(path).is_file()
    endpoints = mac_route("pending", path=path)
    files = [{"filename": path, "status": "removed", "patch": "-portable content"}]
    if path.endswith(".md"):
        files.append(
            {
                "filename": "tests/test_table_writer.py",
                "status": "modified",
                "patch": "+portable change",
            }
        )
    endpoints[f"repos/{REPO}/compare/{PR_BASE}...{PR_HEAD}?per_page=1"]["files"] = files
    pull = {"base": {"sha": PR_BASE, "ref": "main"}, "head": {"sha": PR_HEAD}}
    result = ci_capacity_macos.forecast(
        REPO, pull, endpoints.__getitem__, check_certificate=False
    )
    assert bool(result.get(ci_capacity_macos.AREA)) is expected
