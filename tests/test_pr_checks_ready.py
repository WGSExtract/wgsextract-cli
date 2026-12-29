"""Ready-gate regressions for local certificate commit statuses (#3048)."""

from __future__ import annotations

from typing import Any

import pytest

from scripts.ci_certifications import BUILD_CONTEXTS, CONTEXTS
from scripts.pr_checks_ready import checks_ready

CI_POLICY = True

REPOSITORY = "WGSExtract/wgsextract-cli"
COMPARE_LINK = f"https://github.com/{REPOSITORY}/compare/{'a' * 40}...{'b' * 40}"


@pytest.fixture
def hosted_checks() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "workflow": "PR area checks",
            "bucket": "pass",
            "link": f"https://github.com/{REPOSITORY}/actions/runs/10/job/{index}",
        }
        for index, name in enumerate(("changes", "required", "Ready PR area checks"))
    ]


@pytest.fixture
def ready_runs() -> list[dict[str, Any]]:
    return [
        {
            "id": 10,
            "workflow_id": 1,
            "head_sha": "b" * 40,
            "status": "completed",
            "conclusion": "success",
        }
    ]


@pytest.mark.parametrize("context", sorted(CONTEXTS | BUILD_CONTEXTS))
@pytest.mark.parametrize("link", ["", COMPARE_LINK, "https://example.invalid/log"])
@pytest.mark.parametrize("bucket", ["pass", "fail", "pending"])
def test_checks_ready_ignores_certificate_status_links(
    hosted_checks: list[dict[str, Any]],
    ready_runs: list[dict[str, Any]],
    context: str,
    link: str,
    bucket: str,
) -> None:
    certificate = {"name": context, "workflow": "", "bucket": bucket, "link": link}
    assert checks_ready(
        [*hosted_checks, certificate],
        run_id=10,
        runs=ready_runs,
        repository=REPOSITORY,
    )


@pytest.mark.parametrize(
    "context", ["local-ci/macos-arm64", "local-ci/macos/gui-ci/test"]
)
@pytest.mark.parametrize("hosted_bucket", ["pass", "fail", "pending", "missing"])
def test_checks_ready_failed_certificate_still_requires_hosted_fallback(
    hosted_checks: list[dict[str, Any]],
    ready_runs: list[dict[str, Any]],
    context: str,
    hosted_bucket: str,
) -> None:
    certificate = {
        "name": context,
        "workflow": "",
        "bucket": "fail",
        "state": "FAILURE",
        "link": COMPARE_LINK,
    }
    if hosted_bucket == "missing":
        hosted_checks = []
    else:
        hosted_checks[-1]["bucket"] = hosted_bucket
    assert checks_ready(
        [*hosted_checks, certificate],
        run_id=10,
        runs=ready_runs,
        repository=REPOSITORY,
    ) is (hosted_bucket == "pass")


@pytest.mark.parametrize(
    ("name", "workflow"),
    [("local-ci/outsider", ""), ("unverified", ""), ("local-ci/macos-arm64", "Other")],
)
@pytest.mark.parametrize("link", [COMPARE_LINK, "https://example.invalid/check"])
def test_checks_ready_does_not_ignore_non_attestation_checks(
    hosted_checks: list[dict[str, Any]],
    ready_runs: list[dict[str, Any]],
    name: str,
    workflow: str,
    link: str,
) -> None:
    check = {"name": name, "workflow": workflow, "bucket": "pass", "link": link}
    assert not checks_ready(
        [*hosted_checks, check],
        run_id=10,
        runs=ready_runs,
        repository=REPOSITORY,
    )
