"""Fixture-backed weekly review; no GitHub credentials or network needed."""

import gzip
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import zipfile
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.ci_efficiency_report import stamp
from scripts.ci_github import GitHub, gh_api_bytes
from scripts.ci_test_usefulness import summarize
from scripts.ci_test_usefulness_inputs import Case, Report, artifact_rows, junit
from scripts.ci_test_usefulness_report import measure, publish
from wgsextract_cli.core.file_lock import build_lock

CI_POLICY = True

REPOSITORY = "owner/repo"
TEST_FILE = "tests/test_fast.py"
SOURCE = "src/wgsextract_cli/feature.py"
SHA = "a" * 40


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.org",
            *args,
        ],
        text=True,
        encoding="utf-8",
    ).strip()


class FixtureGitHub(GitHub):
    def __init__(self) -> None:
        super().__init__(REPOSITORY)
        self.runs: list[dict[str, Any]] = []
        self.artifacts: list[dict[str, Any]] = []
        self.downloads: dict[int, bytes] = {}
        self.issues: list[dict[str, Any]] = []

    def runs_between(
        self, start: datetime, end: datetime, *, workflow: str = "", status: str = ""
    ) -> list[dict[str, Any]]:
        return [
            r
            for r in self.runs
            if start <= stamp(r["created_at"]) <= end
            and r["path"].endswith("/" + workflow)
            and (not status or r["conclusion"] == status)
        ]

    def api(self, method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        url = urlsplit(path)
        query = parse_qs(url.query)
        name = query.get("name", [""])[0]
        if method == "GET":
            if url.path == "actions/artifacts":
                start = (int(query.get("page", ["1"])[0]) - 1) * 100
                return {
                    "artifacts": [a for a in self.artifacts if a["name"] == name][
                        start : start + 100
                    ]
                }
            if url.path == "actions/workflows/ubuntu_ci.yml/runs":
                status = query.get("status", [""])[0]
                return {
                    "workflow_runs": [
                        r
                        for r in self.runs
                        if r["event"] == "schedule"
                        and (status in ("", "completed") or r["conclusion"] == status)
                    ]
                }
            if url.path.startswith("actions/runs/") and url.path.endswith("/artifacts"):
                return {
                    "artifacts": [
                        a
                        for a in self.artifacts
                        if a["name"] == name
                        and a["workflow_run"]["id"] == int(url.path.split("/")[2])
                    ]
                }
            if url.path == "issues":
                return [issue.copy() for issue in self.issues]
        assert data is not None, (method, path)
        if method == "POST" and url.path == "issues":
            issue = {
                **data,
                "number": len(self.issues) + 1,
                "state": "open",
                "user": {"login": "github-actions[bot]"},
                "labels": [{"name": label} for label in data["labels"]],
            }
            self.issues.append(issue)
            return issue
        issue = self.issues[int(url.path.split("/")[1]) - 1]
        if method == "PATCH":
            issue.update(data)
        elif method == "POST" and url.path.endswith("/labels"):
            issue["labels"] += [{"name": label} for label in data["labels"]]
        else:
            raise AssertionError((method, path))
        return issue

    def download(self, path: str) -> bytes:
        return self.downloads[int(path.split("/")[-2])]

    def run(
        self,
        number: int,
        created: str,
        xml: str,
        *,
        nightly: bool = False,
        zip_digest: bool = True,
        extra_members: dict[str, bytes] | None = None,
    ) -> None:
        self.runs.append(
            {
                "id": number,
                "head_sha": SHA,
                "created_at": created,
                "run_attempt": 1,
                "head_repository": {"full_name": REPOSITORY},
                "conclusion": "success",
                "path": ".github/workflows/"
                + ("ubuntu_ci.yml" if nightly else "pr_ci.yml"),
                "event": "schedule" if nightly else "pull_request",
                "head_branch": "main" if nightly else "work",
            }
        )
        self.artifact(
            number,
            created,
            "tests-ubuntu-all",
            "pytest.xml",
            xml.encode(),
            extra_members=extra_members,
        )
        if not zip_digest:
            self.artifacts[-1]["digest"] = "sha256:wrong"

    def artifact(
        self,
        run: int,
        created: str,
        name: str,
        member: str,
        data: bytes,
        *,
        expired: bool = False,
        extra_members: dict[str, bytes] | None = None,
    ) -> None:
        raw = io.BytesIO()
        with zipfile.ZipFile(
            raw, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
        ) as zipped:
            zipped.writestr(member, data)
            for path, content in (extra_members or {}).items():
                zipped.writestr(path, content)
        aid = len(self.artifacts) + 1
        self.downloads[aid] = raw.getvalue()
        self.artifacts.append(
            {
                "id": aid,
                "name": name,
                "created_at": created,
                "expired": expired,
                "size_in_bytes": len(self.downloads[aid]),
                "digest": "sha256:" + hashlib.sha256(self.downloads[aid]).hexdigest(),
                "workflow_run": {
                    "id": run,
                    "head_sha": SHA,
                    "repository_id": 3,
                    "head_repository_id": 3,
                },
            }
        )


def pytest_xml(names: dict[str, str]) -> str:
    tests = "".join(
        f'<testcase classname="tests.test_fast" name="{name}" time="10">{outcome}</testcase>'
        for name, outcome in names.items()
    )
    return f"<testsuites><testsuite>{tests}</testsuite></testsuites>"


def observation_map(run: int) -> bytes:
    return gzip.compress(
        json.dumps(
            {
                "manifest": {
                    "schema": 2,
                    "source_sha": SHA,
                    "run_id": run,
                    "attempt": 1,
                    "profile": "ubuntu-x64/all/skip-independent=false",
                },
                "modules": {SOURCE: [TEST_FILE]},
            }
        ).encode()
    )


@pytest.fixture(scope="module")
def _git_templates(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from tests.fixture_cache_paths import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "ci-test-usefulness-git")
    cache_root.mkdir(parents=True, exist_ok=True)
    ready = cache_root / ".ready"
    if not ready.is_file():
        with build_lock(str(cache_root / ".build.lock")):
            if not ready.is_file():
                empty = cache_root / "empty"
                empty.mkdir(exist_ok=True)
                git(empty, "init", "-q")

                staged = cache_root / "staged"
                shutil.copytree(empty, staged, dirs_exist_ok=True)
                (staged / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
                (staged / TEST_FILE).write_text(
                    "def test_case():\n    pass\n", encoding="utf-8"
                )
                git(staged, "add", TEST_FILE)

                committed = cache_root / "committed"
                shutil.copytree(staged, committed, dirs_exist_ok=True)
                git(committed, "commit", "-qm", "Initial tests")

                ready.write_text("ok\n", encoding="utf-8")
    return cache_root


def _copy_git_template(templates: Path, name: str, dest: Path) -> None:
    shutil.copytree(templates / name, dest, dirs_exist_ok=True)


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if os.name == "nt":
        pytest.skip("Fake gh executable uses a POSIX launcher")
    gh = tmp_path / "gh"
    quoted_root = shlex.quote(str(tmp_path))
    script = (
        "#!/bin/sh\n"
        "set -eu\n"
        'if [ "$#" -ne 2 ] || [ "$1" != "api" ]; then\n'
        '    printf "unexpected gh args\\n" >&2\n'
        "    exit 2\n"
        "fi\n"
        'case "$2" in\n'
        f"    repos/{REPOSITORY}/actions/artifacts/*/zip)\n"
        '        rest="${2%/zip}"\n'
        '        artifact="${rest##*/}"\n'
        '        case "$artifact" in\n'
        "            ''|*[!0-9]*)\n"
        '                printf "invalid artifact id\\n" >&2\n'
        "                exit 2\n"
        "                ;;\n"
        "        esac\n"
        "        ;;\n"
        "    *)\n"
        '        printf "unexpected gh endpoint: %s\\n" "$2" >&2\n'
        "        exit 2\n"
        "        ;;\n"
        "esac\n"
        f"root={quoted_root}\n"
        'attempts_file="$root/$artifact.attempts"\n'
        "prev=0\n"
        'if [ -f "$attempts_file" ]; then\n'
        '    IFS= read -r prev < "$attempts_file" || true\n'
        "fi\n"
        "attempt=$((prev + 1))\n"
        'printf "%s" "$attempt" > "$attempts_file"\n'
        'errors_file="$root/$artifact.errors"\n'
        'if [ -f "$errors_file" ]; then\n'
        "    idx=0\n"
        '    while IFS= read -r line || [ -n "$line" ]; do\n'
        "        idx=$((idx + 1))\n"
        '        if [ "$idx" -eq "$attempt" ]; then\n'
        '            printf "%s\\n" "$line" >&2\n'
        "            exit 1\n"
        "        fi\n"
        '    done < "$errors_file"\n'
        "fi\n"
        'zip_file="$root/$artifact.zip"\n'
        'if [ ! -f "$zip_file" ]; then\n'
        '    printf "missing artifact zip: %s\\n" "$zip_file" >&2\n'
        "    exit 2\n"
        "fi\n"
        'exec cat "$zip_file"\n'
    )
    gh.write_bytes(script.encode("utf-8"))
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return tmp_path


@pytest.mark.parametrize(
    ("errors", "attempts", "succeeds"),
    [
        (["gh: unavailable (HTTP 503)"], 2, True),
        (["gh: API rate limit exceeded (HTTP 403)"] * 4, 3, False),
        (["gh: expired (HTTP 410)"], 1, False),
    ],
)
def test_gh_artifact_download_retries_only_transient_errors(
    fake_gh: Path,
    monkeypatch: pytest.MonkeyPatch,
    errors: list[str],
    attempts: int,
    succeeds: bool,
) -> None:
    delays: list[float] = []
    monkeypatch.setattr("scripts.ci_github.sleep", delays.append)
    (fake_gh / "17.errors").write_text("\n".join(errors), encoding="utf-8")
    archive = b"PK\x03\x04\0\xff"
    (fake_gh / "17.zip").write_bytes(archive)
    endpoint = f"repos/{REPOSITORY}/actions/artifacts/17/zip"
    if succeeds:
        assert gh_api_bytes(endpoint, retry=True) == archive
    else:
        from scripts.ci_github import GhApiError

        with pytest.raises(GhApiError) as error:
            gh_api_bytes(endpoint, retry=True)
        assert errors[attempts - 1] in str(error.value)
    assert int((fake_gh / "17.attempts").read_text(encoding="utf-8")) == attempts
    assert len(delays) == attempts - 1
    assert delays == sorted(set(delays)) and all(delay > 0 for delay in delays)


def test_gh_artifact_download_does_not_retry_past_the_shared_deadline(
    fake_gh: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.ci_github import GhApiError

    monkeypatch.setattr("scripts.ci_github.monotonic", lambda: 10.0)
    (fake_gh / "17.errors").write_text("gh: unavailable (HTTP 503)", encoding="utf-8")
    endpoint = f"repos/{REPOSITORY}/actions/artifacts/17/zip"
    with pytest.raises(GhApiError, match="HTTP 503"):
        gh_api_bytes(endpoint, retry=True, deadline=10.5)
    with pytest.raises(GhApiError, match="deadline reached"):
        gh_api_bytes(endpoint, retry=True, deadline=10)
    assert (fake_gh / "17.attempts").read_text(encoding="utf-8") == "1"


@pytest.mark.parametrize(
    "kind", ["junit", "coverage", "coverage-deadline", "all-junit", "all-coverage"]
)
def test_weekly_review_records_artifact_download_failures_without_counting_a_pass(
    tmp_path: Path,
    fake_gh: Path,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    _git_templates: Path,
) -> None:
    _copy_git_template(_git_templates, "committed", tmp_path)
    api = FixtureGitHub()
    created = "2026-11-18T10:00:00Z"
    api.run(10, created, pytest_xml({"test_case": ""}), nightly=True)
    if kind in {"coverage", "coverage-deadline", "all-coverage"}:
        if kind == "coverage":
            api.artifact(
                10,
                created,
                "linux-test-observations-1",
                "linux.json.gz",
                observation_map(10),
            )
        elif kind == "all-coverage":
            api.artifacts.clear()
        api.artifact(
            10,
            "2026-11-18T10:01:00Z",
            "linux-test-observations-1",
            "linux.json.gz",
            b"unavailable",
        )
    else:
        if kind == "all-junit":
            api.artifacts[0]["size_in_bytes"] = 17_018_953
        api.run(20, created, pytest_xml({"test_case": "<failure/>"}))
    failed = api.artifacts[-1]
    aid = failed["id"]
    for artifact, archive in api.downloads.items():
        if artifact != aid:
            (fake_gh / f"{artifact}.zip").write_bytes(archive)
    transport_status = "HTTP 410"
    if kind == "coverage-deadline":
        transport_status = "HTTP 503"
        attempted_coverage = fake_gh / f"{aid}.attempts"
        monkeypatch.setattr(
            "scripts.ci_github.monotonic",
            lambda: monotonic() + (20 * 60 if attempted_coverage.exists() else 0),
        )
    (fake_gh / f"{aid}.errors").write_text(
        f'Get "https://example.invalid/archive?sig=private": gh: error ({transport_status})',
        encoding="utf-8",
    )
    output = tmp_path / "report.json"
    now = stamp("2026-11-23T06:43:00Z")
    if kind.startswith("all-"):
        with pytest.raises(RuntimeError, match="No readable JUnit") as error:
            measure(api, tmp_path, now, 90, output)
        assert transport_status in str(error.value)
        if kind == "all-junit":
            assert "ZIP size exceeds the limit" in str(error.value)
        assert not output.exists()
        return
    body = measure(api, tmp_path, now, 90, output)
    payload = output.read_text(encoding="utf-8")
    report = json.loads(payload)
    assert report["junit_artifacts"] == 1
    assert report["tests"][0]["passes"] == 1
    assert report["artifacts_without_junit"] == 0
    (warning,) = report["artifact_warnings"]
    assert warning["artifact"] == aid
    assert warning["name"] == failed["name"]
    assert warning["run"] == failed["workflow_run"]["id"]
    assert warning["code"] == "download_failed"
    assert transport_status in warning["reason"]
    assert "sig=private" not in payload and "sig=private" not in body
    assert "**Warning:**" in body
    if kind == "coverage":
        assert report["coverage_map_sha"] == SHA
        assert SOURCE in report["coverage_by_test_file"][TEST_FILE]


@pytest.mark.parametrize("lookup", ["junit", "coverage"])
def test_weekly_review_bounds_evidence_discovery(
    tmp_path: Path,
    fake_gh: Path,
    monkeypatch: pytest.MonkeyPatch,
    lookup: str,
    _git_templates: Path,
) -> None:
    endpoint = (
        "actions/artifacts?"
        if lookup == "junit"
        else "actions/workflows/ubuntu_ci.yml/runs?"
    )

    class SlowDiscovery(FixtureGitHub):
        def api(
            self, method: str, path: str, data: dict[str, Any] | None = None
        ) -> Any:
            if path.startswith(endpoint):
                monkeypatch.setattr(
                    "scripts.ci_github.monotonic", lambda: monotonic() + 20 * 60
                )
                return GitHub.api(self, method, path, data)
            return super().api(method, path, data)

    _copy_git_template(_git_templates, "staged", tmp_path)
    api = SlowDiscovery()
    api.run(10, "2026-11-18T10:00:00Z", pytest_xml({"test_case": ""}))
    (fake_gh / "1.zip").write_bytes(api.downloads[1])
    output = tmp_path / "report.json"
    if lookup == "junit":
        with pytest.raises(subprocess.TimeoutExpired):
            measure(api, tmp_path, stamp("2026-11-23T06:43:00Z"), 90, output)
        assert not output.exists()
        return
    body = measure(api, tmp_path, stamp("2026-11-23T06:43:00Z"), 90, output)
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["tests"][0]["passes"] == 1
    assert report["coverage_map_sha"] is None
    assert report["coverage_lookup_timed_out"]
    assert "**Warning:** Coverage artifact discovery" in body


@pytest.mark.parametrize(
    "invalid", ["oversized", "duplicate", "coverage-fallback", "coverage-missing"]
)
def test_weekly_review_excludes_rejected_artifact(
    tmp_path: Path,
    invalid: str,
    _git_templates: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _copy_git_template(_git_templates, "committed", tmp_path)
    api = FixtureGitHub()
    created = "2026-11-18T10:00:00Z"
    xml = pytest_xml({"test_case": ""})
    api.run(10, created, xml, nightly=True)
    member = "pytest.xml"
    if invalid.startswith("coverage-"):
        valid = observation_map(10)
        raw = gzip.decompress(valid)
        monkeypatch.setattr(
            "scripts.ci_test_usefulness_inputs.MAX_OBSERVATION_BYTES", len(raw)
        )
        if invalid == "coverage-fallback":
            api.artifact(
                10, created, "linux-test-observations-1", "linux.json.gz", valid
            )
        api.artifact(
            10,
            "2026-11-18T10:01:00Z",
            "linux-test-observations-1",
            "linux.json.gz",
            gzip.compress(raw + b" "),
        )
    elif invalid == "oversized":
        api.artifact(
            10, created, "tests-windows-all", member, xml.encode().ljust(17_018_953)
        )
    else:
        with pytest.warns(UserWarning, match="Duplicate name"):
            api.artifact(
                10,
                created,
                "tests-windows-all",
                member,
                b"not JUnit",
                extra_members={member: b"also not JUnit"},
            )
    output = tmp_path / "report.json"
    body = measure(
        api, tmp_path, stamp("2026-11-23T06:43:00Z"), 90, output, download=api.download
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["junit_artifacts"] == 1
    assert report["tests"][0]["passes"] == 1
    (warning,) = report["artifact_warnings"]
    assert warning["artifact"] == api.artifacts[-1]["id"]
    assert warning["run"] == 10
    if invalid.startswith("coverage-"):
        assert warning["name"] == "linux-test-observations-1"
        assert warning["code"] == "size_limit"
        assert warning["reason"] == "Oversized observation map"
        if invalid == "coverage-fallback":
            assert report["coverage_map_sha"] == SHA
            assert SOURCE in report["coverage_by_test_file"][TEST_FILE]
            assert "coverage map (unavailable this week)" not in body
        else:
            assert report["coverage_map_sha"] is None
            assert report["coverage_by_test_file"] == {}
            assert "coverage map (unavailable this week)" in body
    else:
        assert warning["name"] == "tests-windows-all"
    if invalid == "oversized":
        assert warning["code"] == "size_limit"
        assert "Expanded" in warning["reason"]
    elif invalid == "duplicate":
        assert warning["code"] == "duplicate_member"
        assert "Duplicate member" in warning["reason"]
    assert "**Warning:**" in body


def test_weekly_review_links_cost_and_candidates_to_observed_code_changes(
    tmp_path: Path, _git_templates: Path
) -> None:
    _copy_git_template(_git_templates, "empty", tmp_path)
    (tmp_path / TEST_FILE).parent.mkdir()
    (tmp_path / SOURCE).parent.mkdir(parents=True)
    (tmp_path / SOURCE).write_text("value = 1\n", encoding="utf-8")
    (tmp_path / TEST_FILE).write_text(
        "def test_slow_duplicate():\n    assert check(1)\n\n"
        "def test_same():\n    assert check(1)\n\n"
        "def test_variant():\n    assert check(2)\n\n"
        "def test_flake():\n    assert another_check()\n",
        encoding="utf-8",
    )
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Initial tests and source")
    (tmp_path / SOURCE).write_text("value = 2\n", encoding="utf-8")
    git(tmp_path, "commit", "-qam", "Change covered source")
    changed = git(tmp_path, "rev-parse", "HEAD")

    api = FixtureGitHub()
    outcomes = {
        "test_slow_duplicate": "",
        "test_same": "",
        "test_variant": "",
        "test_flake": "",
        "test_removed": "",
    }
    for hour in range(1, 16):
        api.run(
            hour,
            f"2026-11-18T{hour:02d}:00:00Z",
            pytest_xml(
                {
                    **outcomes,
                    "test_flake": "<failure/>" if hour == 1 else "",
                }
            ),
        )
    api.run(16, "2026-11-22T10:00:00Z", pytest_xml(outcomes), nightly=True)
    # Another job failed after the nightly pytest job uploaded valid coverage.
    api.runs[-1]["conclusion"] = "failure"
    api.artifact(
        16,
        "2026-11-22T10:10:00Z",
        "linux-test-observations-1",
        "linux.json.gz",
        observation_map(16),
    )
    api.run(17, "2026-11-23T00:00:00Z", pytest_xml({"test_flake": "<error/>"}))
    historical_junit = pytest_xml({"test_other": ""}).replace(
        "tests.test_fast", "tests.test_historical"
    )
    historical_scope = b'{"ran": ["tests/test_historical.py"], "skipped": {}}'
    api.run(
        18,
        "2026-11-21T10:00:00Z",
        historical_junit,
        nightly=True,
        extra_members={"test-scope.json": historical_scope},
    )
    api.run(
        19,
        "2026-11-22T12:00:00Z",
        historical_junit,
        nightly=True,
        extra_members={"shard-count": b"2", "test-scope.json": historical_scope},
    )
    api.run(
        20,
        "2026-11-22T14:00:00Z",
        historical_junit.replace(' time="10"', ""),
        nightly=True,
        extra_members={"test-scope.json": historical_scope},
    )
    api.run(
        21,
        "2026-11-22T16:00:00Z",
        historical_junit,
        nightly=True,
        extra_members={
            "test-scope.json": (
                b'{"ran": ["tests/test_historical.py", "tests/test_fast.py"], "skipped": {}}'
            ),
        },
    )
    api.artifact(
        1,
        "2026-11-18T01:06:00Z",
        "tests-ubuntu-shard-2",
        "pytest.xml",
        b"unavailable",
        expired=True,
    )
    output = tmp_path / "report.json"
    body = measure(
        api, tmp_path, stamp("2026-11-23T06:43:00Z"), 90, output, download=api.download
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["expired_artifacts"] == 1
    assert report["coverage_by_test_file"][TEST_FILE][SOURCE] == {
        "sha": changed,
        "date": git(tmp_path, "show", "-s", "--format=%cs"),
        "path": SOURCE,
    }
    tests = {row["test"].split("::")[1]: row for row in report["tests"]}
    assert tests["test_slow_duplicate"]["nightly_overlap_seconds"] == 150
    assert tests["test_slow_duplicate"]["median_seconds"] == 10
    assert tests["test_flake"]["failures"] == 1
    assert tests["test_flake"]["same_pr_head_failure_then_pass_runs"] == [[1, 2]]
    assert tests["test_flake"]["same_sha_failure_then_pass_runs"] == []
    move = body.split("### Move to nightly")[1].split("###")[0]
    assert "test_slow_duplicate" in move and "test_flake" not in move
    assert "test_removed" not in move and tests["test_removed"]["passes"] == 16
    assert f"/commit/{changed}" in move
    assert "Parametrize" in body and "review removing" in body
    assert "20 JUnit artifacts" in body and "/actions/runs/90" in body
    budget = next(
        line for line in body.splitlines() if line.startswith("**Test budget")
    )
    assert "/actions/runs/18" in budget and "10/" in budget


def test_artifact_discovery_needs_only_recent_history() -> None:
    class HistoricArtifacts(FixtureGitHub):
        def api(
            self, method: str, path: str, data: dict[str, Any] | None = None
        ) -> Any:
            query = parse_qs(urlsplit(path).query)
            if query.get("page") == ["3"]:
                raise AssertionError("Long-expired history should not be queried")
            return super().api(method, path, data)

    api = HistoricArtifacts()
    for index in range(200):
        api.artifacts.append(
            {
                "id": index,
                "name": "tests-ubuntu-all",
                "created_at": "2026-11-18T10:00:00Z"
                if index == 99
                else "2026-10-01T10:00:00Z",
            }
        )
    rows = artifact_rows(
        api, stamp("2026-11-16T00:00:00Z"), stamp("2026-11-23T00:00:00Z")
    )
    assert [row["id"] for row in rows] == [99]


def test_junit_skips_and_teardown_errors_are_not_successes() -> None:
    data = b"""<testsuite>
    <testcase classname="tests.test_fast.Scenarios" name="test_case[1]" time="2"/>
    <testcase classname="tests.test_fast.Scenarios" name="test_case[1]" time="1"><error/></testcase>
    <testcase classname="test_fast" name="test_missing_tool" time="1"/>
    <testcase classname="test_fast" name="test_missing_tool" time="NaN"><skipped/></testcase>
    <testcase classname="tests.test_removed" name="test_removed"/>
    </testsuite>"""
    cases, unmapped = junit(data, {TEST_FILE})
    assert cases == (
        Case(f"{TEST_FILE}::Scenarios::test_case[1]", "fail", 3),
        Case(f"{TEST_FILE}::test_missing_tool", "skip", 1),
    )
    assert unmapped == 1
    with pytest.raises(ValueError, match="document type"):
        junit(b"<!DOCTYPE testsuite><testsuite/>", {TEST_FILE})


def test_passing_different_code_or_os_does_not_make_a_flake() -> None:
    node = f"{TEST_FILE}::test_flake"
    reports = [
        Report(
            i,
            i,
            sha,
            stage,
            os,
            suite,
            stamp(f"2026-11-18T0{i}:00:00Z"),
            (Case(node, result, 10),),
        )
        for i, (sha, stage, os, suite, result) in enumerate(
            [
                (SHA, "PR", "ubuntu", "pytest.xml", "fail"),
                ("b" * 40, "PR", "ubuntu", "pytest.xml", "pass"),
                (SHA, "PR", "windows", "pytest.xml", "pass"),
                (SHA, "nightly", "ubuntu", "pytest.xml", "pass"),
                (SHA, "PR", "ubuntu", "e2e-fake.xml", "pass"),
                (SHA, "PR", "ubuntu", "pytest.xml", "skip"),
            ],
            start=1,
        )
    ]
    result = summarize(reports)[node]
    assert not result.same_pr_head and not result.flakes


def test_busy_lane_retains_same_sha_failure_and_pass_in_the_sample(
    tmp_path: Path, _git_templates: Path
) -> None:
    _copy_git_template(_git_templates, "staged", tmp_path)
    api = FixtureGitHub()
    for minute in range(50):
        api.run(
            minute + 1,
            f"2026-11-18T10:{minute:02d}:00Z",
            pytest_xml({"test_case": "<failure/>" if minute == 0 else ""}),
        )
        if minute > 1:
            unique_sha = f"{minute:040x}"
            api.runs[-1]["head_sha"] = unique_sha
            api.artifacts[-1]["workflow_run"]["head_sha"] = unique_sha
    api.runs[0]["conclusion"] = "failure"
    output = tmp_path / "report.json"
    body = measure(
        api, tmp_path, stamp("2026-11-23T06:43:00Z"), 90, output, download=api.download
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert 0 < report["sampled_out_artifacts"] < 50
    assert report["tests"][0]["same_pr_head_failure_then_pass_runs"] == [[1, 2]]
    assert "left out of the sample" in body


def test_duplicate_candidates_need_distinct_runs_not_several_platforms(
    tmp_path: Path, _git_templates: Path
) -> None:
    _copy_git_template(_git_templates, "empty", tmp_path)
    (tmp_path / TEST_FILE).parent.mkdir()
    (tmp_path / TEST_FILE).write_text(
        "def test_first():\n    assert check()\n\n"
        "def test_second():\n    assert check()\n",
        encoding="utf-8",
    )
    git(tmp_path, "add", ".")
    api = FixtureGitHub()
    xml = pytest_xml({"test_first": "", "test_second": ""})
    for run in (1, 2):
        created = f"2026-11-18T0{run}:00:00Z"
        api.run(run, created, xml)
        for platform in ("windows", "macos"):
            api.artifact(
                run, created, f"tests-{platform}-all", "pytest.xml", xml.encode()
            )
    output = tmp_path / "report.json"
    measure(
        api, tmp_path, stamp("2026-11-23T06:43:00Z"), 90, output, download=api.download
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert all(row["passes"] == 6 for row in report["tests"])
    assert report["similar_tests"] == []


@pytest.mark.parametrize("corrupt", ["digest", "coverage-provenance", "coverage-json"])
def test_corrupt_artifact_does_not_publish_a_false_clean_week(
    tmp_path: Path, _git_templates: Path, corrupt: str
) -> None:
    _copy_git_template(_git_templates, "empty", tmp_path)
    api = FixtureGitHub()
    created = "2026-11-18T10:00:00Z"
    api.run(1, created, pytest_xml({}), zip_digest=corrupt != "digest", nightly=True)
    message = "digest mismatch"
    if corrupt.startswith("coverage-"):
        api.artifact(
            1,
            created,
            "linux-test-observations-1",
            "linux.json.gz",
            observation_map(2)
            if corrupt == "coverage-provenance"
            else gzip.compress(b"{"),
        )
        message = (
            "provenance mismatch" if corrupt == "coverage-provenance" else "Expecting"
        )
    output = tmp_path / "report.json"
    with pytest.raises(ValueError, match=message):
        measure(
            api,
            tmp_path,
            stamp("2026-11-23T06:43:00Z"),
            90,
            output,
            download=api.download,
        )
    assert not output.exists()


def test_publication_updates_one_bot_issue_even_if_closed_or_relabelled() -> None:
    api = FixtureGitHub()
    marker = "<!-- weekly-test-usefulness:v1 -->\n"
    old = publish(api, marker + "Week one")
    issue = api.issues[0]
    issue.update(state="closed", labels=[{"name": "other"}])
    assert publish(api, marker + "Week two") == old
    assert publish(api, marker + "Week two") == old
    assert len(api.issues) == 1
    assert issue["body"].endswith("Week two")
    assert issue["state"] == "open"
    assert {label["name"] for label in issue["labels"]} == {"other", "efficiency"}
