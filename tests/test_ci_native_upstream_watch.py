"""Tests for scripts.ci_native_upstream_watch (PROD-14)."""

from __future__ import annotations

import json
import subprocess
import urllib.error
from pathlib import Path

import pytest

from scripts import ci_native_upstream_watch as watch

CI_POLICY = True


def test_normalize_tag_strips_v_prefixes() -> None:
    assert watch.normalize_tag("v1.24.1") == "1.24.1"
    assert watch.normalize_tag("v.2.0.5") == "2.0.5"
    assert watch.normalize_tag("V0.19.0") == "0.19.0"
    assert watch.normalize_tag("2.28") == "2.28"


def test_load_upstream_pins_and_locked_hts_from_repo() -> None:
    pins = watch.load_upstream_pins()
    assert pins
    assert all(pin.repository and pin.ref for pin in pins)

    locked = watch.load_locked_hts_versions()
    assert set(locked) == {"htslib", "samtools", "bcftools"}
    assert all(locked[pkg] for pkg in ("htslib", "samtools", "bcftools"))


def test_evaluate_detects_drift_commit_pins_and_advisories(tmp_path: Path) -> None:
    (tmp_path / "native").mkdir()
    (tmp_path / "native" / "upstream.toml").write_text(
        "[[source]]\n"
        'build = "htslib"\n'
        'repository = "samtools/htslib"\n'
        'ref = "1.24"\n'
        'recipes = ["native/htslib.recipe"]\n\n'
        "[[source]]\n"
        'build = "bwa-mem3"\n'
        'repository = "fg-labs/bwa-mem3"\n'
        'ref = "v0.19.0"\n'
        'recipes = ["native/bwa-mem3.recipe"]\n\n'
        "[[source]]\n"
        'build = "pinned-commit"\n'
        'repository = "example/tool"\n'
        'ref = "0123456789abcdef0123456789abcdef01234567"\n'
        'recipes = ["native/tool.recipe"]\n',
        encoding="utf-8",
    )
    (tmp_path / "pixi.lock").write_text(
        "  - conda: https://conda.anaconda.org/bioconda/linux-64/htslib-1.24-h000_0.conda\n"
        "  - conda: https://conda.anaconda.org/bioconda/linux-64/samtools-1.25-h000_0.conda\n",
        encoding="utf-8",
    )

    latest_tags = {
        "samtools/htslib": "1.25",
        "fg-labs/bwa-mem3": "0.19.0",
    }

    def fake_osv(name: str, version: str) -> list[watch.Advisory]:
        if name == "htslib" and version == "1.24":
            return [
                watch.Advisory(
                    source="OSV",
                    id="CVE-2026-0001",
                    target="htslib",
                    version="1.24",
                    summary="Heap overflow fixed in 1.24.1",
                    url="https://osv.dev/vulnerability/CVE-2026-0001",
                )
            ]
        return []

    drift, locked, advisories, advisory_errors = watch.evaluate(
        tmp_path,
        tag_fetcher=lambda repo: latest_tags.get(repo),
        osv_querier=fake_osv,
        ghsa_querier=lambda _repo, _ver: [],
    )
    by_build = {item.build: item for item in drift}
    assert by_build["htslib"].status == "drifted"
    assert by_build["htslib"].latest == "1.25"
    assert by_build["bwa-mem3"].status == "current"
    assert by_build["pinned-commit"].status == "commit-pin"
    assert locked == {"htslib": ["1.24"], "samtools": ["1.25"]}
    # Deduplicated across upstream.toml pin and pixi.lock htslib 1.24.
    assert len(advisories) == 1
    assert advisories[0].id == "CVE-2026-0001"
    assert advisory_errors == []

    report = watch.render_report(drift, locked, advisories, advisory_errors)
    assert watch.ISSUE_MARKER in report
    assert "Drifted native pins:** 1 of 3" in report
    assert "samtools/htslib" in report
    assert "CVE-2026-0001" in report
    assert "htslib" in report and "1.24" in report


def test_advisory_and_tag_failures_never_claim_clean_check(tmp_path: Path) -> None:
    (tmp_path / "native").mkdir()
    (tmp_path / "native" / "upstream.toml").write_text(
        "[[source]]\n"
        'build = "htslib"\n'
        'repository = "samtools/htslib"\n'
        'ref = "1.24"\n'
        'recipes = ["native/htslib.recipe"]\n',
        encoding="utf-8",
    )
    (tmp_path / "pixi.lock").write_text("", encoding="utf-8")

    def failing_post(_url, _payload, _headers):
        raise urllib.error.URLError("OSV timeout")

    def failing_get(_url, _headers):
        raise urllib.error.URLError("GitHub 503")

    osv_res = watch.query_osv_advisories("htslib", "1.24", post_json=failing_post)
    assert osv_res.advisories == ()
    assert osv_res.error is not None and "OSV timeout" in osv_res.error

    ghsa_res = watch.query_github_advisories(
        "samtools/htslib", "1.24", get_json=failing_get
    )
    assert ghsa_res.advisories == ()
    assert ghsa_res.error is not None and "GitHub 503" in ghsa_res.error

    drift, locked, advisories, advisory_errors = watch.evaluate(
        tmp_path,
        tag_fetcher=lambda _repo: None,
        osv_querier=lambda name, ver: watch.query_osv_advisories(
            name, ver, post_json=failing_post
        ),
        ghsa_querier=lambda repo, ver: watch.query_github_advisories(
            repo, ver, get_json=failing_get
        ),
    )
    assert len(advisory_errors) == 2
    assert advisories == []

    report = watch.render_report(drift, locked, advisories, advisory_errors)
    assert "All tag-pinned native sources match" not in report
    assert "No matching advisories reported by OSV or GitHub." not in report
    assert "### Advisory check errors" in report
    assert "OSV timeout" in report
    assert "GitHub 503" in report


def test_github_advisories_filter_by_version_range_and_state() -> None:
    payload = [
        {
            "ghsa_id": "GHSA-old-fixed",
            "state": "published",
            "summary": "Old bug fixed in 1.21",
            "vulnerabilities": [{"vulnerable_version_range": "< 1.21"}],
        },
        {
            "ghsa_id": "GHSA-current-hit",
            "state": "published",
            "summary": "Affects 1.20 through 1.24.0",
            "vulnerabilities": [{"vulnerable_version_range": ">= 1.20, < 1.24.1"}],
        },
        {
            "ghsa_id": "GHSA-withdrawn",
            "state": "withdrawn",
            "summary": "Withdrawn advisory",
            "vulnerabilities": [{"vulnerable_version_range": ">= 1.0"}],
        },
        {
            "ghsa_id": "GHSA-patched-only",
            "state": "published",
            "summary": "Patched in 1.22",
            "vulnerabilities": [{"patched_versions": "1.22"}],
        },
    ]

    hit_124 = watch.query_github_advisories(
        "samtools/htslib", "1.24", get_json=lambda _url, _hdrs: payload
    )
    assert hit_124.error is None
    assert [adv.id for adv in hit_124.advisories] == ["GHSA-current-hit"]

    hit_1241 = watch.query_github_advisories(
        "samtools/htslib", "1.24.1", get_json=lambda _url, _hdrs: payload
    )
    assert hit_1241.error is None
    assert hit_1241.advisories == ()

    hit_121 = watch.query_github_advisories(
        "samtools/htslib", "1.21", get_json=lambda _url, _hdrs: payload
    )
    assert hit_121.error is None
    assert [adv.id for adv in hit_121.advisories] == [
        "GHSA-current-hit",
        "GHSA-patched-only",
    ]


def test_advisory_deduplication_preserves_distinct_affected_versions(
    tmp_path: Path,
) -> None:
    (tmp_path / "native").mkdir()
    (tmp_path / "native" / "upstream.toml").write_text(
        "[[source]]\n"
        'build = "htslib"\n'
        'repository = "samtools/htslib"\n'
        'ref = "1.24"\n'
        'recipes = ["native/htslib.recipe"]\n',
        encoding="utf-8",
    )
    (tmp_path / "pixi.lock").write_text(
        "  - conda: https://conda.anaconda.org/bioconda/linux-64/htslib-1.23-h000_0.conda\n"
        "  - conda: https://conda.anaconda.org/bioconda/osx-arm64/htslib-1.24-h000_0.conda\n",
        encoding="utf-8",
    )

    def multi_ver_osv(name: str, version: str) -> watch.AdvisoryQueryResult:
        if name == "htslib" and version in {"1.23", "1.24"}:
            return watch.AdvisoryQueryResult(
                advisories=(
                    watch.Advisory(
                        source="OSV",
                        id="CVE-2026-9999",
                        target="htslib",
                        version=version,
                        summary="Affects both 1.23 and 1.24",
                        url="https://osv.dev/vulnerability/CVE-2026-9999",
                    ),
                )
            )
        return watch.AdvisoryQueryResult()

    _drift, _locked, advisories, errors = watch.evaluate(
        tmp_path,
        tag_fetcher=lambda _repo: "1.24",
        osv_querier=multi_ver_osv,
        ghsa_querier=lambda _repo, _ver: watch.AdvisoryQueryResult(),
    )
    assert errors == []
    assert [(a.id, a.version) for a in advisories] == [
        ("CVE-2026-9999", "1.24"),
        ("CVE-2026-9999", "1.23"),
    ]


def test_publish_tracking_issue_rejects_untrusted_and_paginates() -> None:
    calls: list[list[str]] = []
    page1 = [
        # Untrusted author spoofing both marker and label: must be ignored.
        {
            "number": 10,
            "user": {"login": "external-attacker"},
            "labels": [{"name": "ci-automation"}],
            "body": f"{watch.ISSUE_MARKER}\nspoofed",
        },
        # Bot issue without the expected ci-automation label: must be ignored.
        {
            "number": 11,
            "user": {"login": "github-actions[bot]"},
            "labels": [{"name": "other"}],
            "body": f"{watch.ISSUE_MARKER}\nunlabeled",
        },
        # Pull request carrying marker and label: must be ignored.
        {
            "number": 12,
            "pull_request": {"url": "https://api.github.com/repos/o/r/pulls/12"},
            "user": {"login": "github-actions[bot]"},
            "labels": [{"name": "ci-automation"}],
            "body": f"{watch.ISSUE_MARKER}\npr",
        },
        *[
            {
                "number": 20 + i,
                "user": {"login": "github-actions[bot]"},
                "labels": [{"name": "ci-automation"}],
                "body": "unrelated ci issue",
            }
            for i in range(97)
        ],
    ]
    page2 = [
        {
            "number": 205,
            "user": {"login": "github-actions[bot]"},
            "labels": [{"name": "ci-automation"}],
            "body": f"{watch.ISSUE_MARKER}\nreal tracking issue on page 2",
        }
    ]

    def fake_runner(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps([page1, page2]), stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    updated = watch.publish_tracking_issue(
        "WGSExtract/wgsextract-cli",
        f"{watch.ISSUE_MARKER}\nnew body",
        runner=fake_runner,
    )
    assert updated == 205
    assert "--paginate" in calls[0]
    assert "--slurp" in calls[0]
    assert calls[1][:4] == ["gh", "issue", "edit", "205"]


def test_publish_tracking_issue_creates_labeled_issue_when_only_untrusted_exist() -> (
    None
):
    calls: list[list[str]] = []
    untrusted_only = [
        [
            {
                "number": 99,
                "user": {"login": "random-user"},
                "labels": [{"name": "ci-automation"}],
                "body": f"{watch.ISSUE_MARKER}\nspoofed",
            }
        ]
    ]

    def fake_runner(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(untrusted_only), stderr=""
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="https://github.com/WGSExtract/wgsextract-cli/issues/301\n",
            stderr="",
        )

    created = watch.publish_tracking_issue(
        "WGSExtract/wgsextract-cli",
        f"{watch.ISSUE_MARKER}\nfresh body",
        runner=fake_runner,
    )
    assert created == 301
    assert calls[1][:3] == ["gh", "issue", "create"]
    assert "--label" in calls[1]
    assert calls[1][calls[1].index("--label") + 1] == watch.ISSUE_LABEL


def test_commit_pin_advisory_passes_full_sha_and_retains_version_ranged_ghsa(
    tmp_path: Path,
) -> None:
    """A 40-char commit SHA starting with '0' must not be truncated before
    version-range matching (which would misparse '0b7b9c57ad84' as version 0)."""
    full_sha = "0b7b9c57ad841234567890abcdef1234567890ab"
    manifest = tmp_path / watch.MANIFEST
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f'[[source]]\nbuild = "deepvariant"\nrepository = "google/deepvariant"\n'
        f'ref = "{full_sha}"\nrecipes = ["packaging/deepvariant"]\n',
        encoding="utf-8",
    )
    seen_versions: list[str] = []
    payload = [
        {
            "ghsa_id": "GHSA-commit-pin-1",
            "state": "published",
            "html_url": "https://github.com/advisories/GHSA-commit-pin-1",
            "summary": "DeepVariant advisory >= 1.0",
            "vulnerabilities": [{"vulnerable_version_range": ">= 1.0"}],
        }
    ]

    def fake_ghsa(repo: str, version: str) -> watch.AdvisoryQueryResult:
        seen_versions.append(version)
        return watch.query_github_advisories(
            repo, version, get_json=lambda _url, _hdrs: payload
        )

    drift, locked, advisories, errors = watch.evaluate(
        tmp_path,
        tag_fetcher=lambda _repo: None,
        osv_querier=lambda _pkg, _ver: watch.AdvisoryQueryResult(advisories=()),
        ghsa_querier=fake_ghsa,
    )
    assert errors == []
    assert seen_versions == [full_sha]
    assert len(advisories) == 1
    assert advisories[0].id == "GHSA-commit-pin-1"
    assert advisories[0].version == full_sha
    report = watch.render_report(drift, locked, advisories, errors)
    assert "`0b7b9c57ad84`" in report
    assert full_sha not in report


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("0.7.19", "0.7.19+build", 0),
        ("1.0.0-rc.9", "1.0.0-rc.10", -1),
        ("1.0.0-1", "1.0.0-alpha", -1),
    ],
)
def test_semver_precedence(left, right, expected):
    from scripts.ci_native_upstream_watch import _compare_versions

    assert _compare_versions(left, right) == expected
