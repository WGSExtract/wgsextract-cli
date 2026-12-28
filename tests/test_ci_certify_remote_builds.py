"""Remote macOS build evidence is published only for an unchanged build setup."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_certify
from scripts.ci_certify_remote import REPOSITORY, certify_remote
from tests.ci_certify_helpers import mark_environments_present
from tests.test_ci_certify_remote import (  # noqa: F401 (fixtures)
    _remote_pr_template,
    remote_pr,
    transport,
)

CI_POLICY = True


def certify_builds(pr: dict[str, Any], builds: list[str]) -> None:
    certify_remote(
        REPOSITORY,
        pr,
        pr["head"]["sha"],
        argparse.Namespace(
            platform_only=False,
            generic_only=False,
            remote="mac-fixture",
            remote_config=Path("config.toml"),
            prepared_only=False,
            builds=builds,
            workers=1,
        ),
    )


def test_plain_certify_on_apple_silicon_runs_only_generic_checks(
    remote_pr: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha = remote_pr["head"]["sha"]
    remote_pr["base"]["sha"] = sha
    mark_environments_present(Path.cwd(), "default", "dev")
    monkeypatch.setattr(sys, "argv", ["ci_certify.py"])
    monkeypatch.setattr(ci_certify, "host_platform", lambda: "macos-arm64")
    monkeypatch.setattr(ci_certify, "pr_head", lambda: (REPOSITORY, remote_pr, sha))
    monkeypatch.setattr(ci_certify, "validate_environments", lambda _: None)
    monkeypatch.setattr(
        ci_certify,
        "generic_commands",
        lambda _: [[sys.executable, "-c", "print('generic checks executed')"]],
    )
    statuses, locks = transport(monkeypatch, remote_pr)
    ci_certify.main()
    assert not locks
    assert [(s["context"], s["state"]) for s in statuses] == [
        ("local-ci/generic", "pending"),
        ("local-ci/generic", "success"),
    ]
    log = Path("out/certify", sha, "generic/run.log")
    assert "generic checks executed" in log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("options", "success"),
    [
        ({"result_extra": {"artifact": "ac" * 32}}, True),
        ({"result_extra": {"artifact": "ac" * 32}, "moved_pr": True}, False),
        ({"result_extra": {"artifact": "ac" * 32}, "binding": "d" * 40}, False),
        ({"result_extra": {"artifact": "-"}}, False),
    ],
)
def test_mac_build_publishes_only_bound_evidence(
    remote_pr: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, Any],
    success: bool,
) -> None:
    statuses, locks = transport(
        monkeypatch, remote_pr, layer="macos/mimalloc/build", **options
    )
    if success:
        certify_builds(remote_pr, ["mimalloc"])
        assert [status["state"] for status in statuses] == ["pending", "success"]
        assert "sha256:log=" in statuses[-1]["description"]
    else:
        with pytest.raises(ValueError):
            certify_builds(remote_pr, ["mimalloc"])
        assert [status["state"] for status in statuses] == ["pending", "error"]
    assert {status["context"] for status in statuses} == {
        "local-ci/macos/mimalloc/build"
    }
    assert locks == ["lock", "unlock"]


@pytest.mark.parametrize("moved_pr", [False, True])
def test_refused_build_leaves_the_other_requested_builds_certifiable(
    remote_pr: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    moved_pr: bool,
) -> None:
    # The worker answers for mimalloc only, so glimpse2 fails its layer binding.
    statuses, locks = transport(
        monkeypatch,
        remote_pr,
        layer="macos/mimalloc/build",
        result_extra={"artifact": "ac" * 32},
        moved_pr=moved_pr,
    )
    message = "HEAD is not the pushed" if moved_pr else "not certified: glimpse2$"
    with pytest.raises(ValueError, match=message):
        certify_builds(remote_pr, ["glimpse2", "mimalloc"])
    refused = [
        ("local-ci/macos/glimpse2/build-arm64", "pending"),
        ("local-ci/macos/glimpse2/build-arm64", "error"),
    ]
    certified = [
        ("local-ci/macos/mimalloc/build", "pending"),
        ("local-ci/macos/mimalloc/build", "success"),
    ]
    assert [(s["context"], s["state"]) for s in statuses] == (
        refused if moved_pr else refused + certified
    )
    assert locks == ["lock", "unlock"]


@pytest.mark.parametrize(
    "changed",
    [
        ".github/actions",
        "pixi.toml",
        "pixi.lock",
        ".github/workflows/verify-macos-build.yml",
        ".github/workflows/mimalloc.yml",
        "scripts/ci_macos_pr_build.py",
        "scripts/ci_certifications.py",
        "scripts/ci_certify_remote_worker.py",
    ],
)
def test_changed_build_setup_refused_before_lease_or_publication(
    remote_pr: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
) -> None:
    statuses, locks = transport(monkeypatch, remote_pr, changed_input=changed)
    with pytest.raises(ValueError, match="use hosted CI for mimalloc"):
        certify_builds(remote_pr, ["mimalloc"])
    assert not locks and not statuses


@pytest.mark.parametrize("changed", ["", ".github/workflows/os_tests.yml"])
def test_combined_mac_certification_publishes_separate_build_and_test_statuses(
    remote_pr: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
) -> None:
    sha = remote_pr["head"]["sha"]
    monkeypatch.setattr(ci_certify, "pr_head", lambda: (REPOSITORY, remote_pr, sha))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ci_certify.py",
            "--remote",
            "mac-fixture",
            "--platform-only",
            "--builds",
            "mimalloc",
        ],
    )
    statuses, locks = transport(
        monkeypatch,
        remote_pr,
        changed_input=changed,
        layer="macos/mimalloc/build",
        then_native=True,
        result_extra={"artifact": "ac" * 32, "pytest_count": 19233, "duration_s": 872},
    )
    if changed:
        with pytest.raises(ValueError, match="use hosted CI for macos-arm64"):
            ci_certify.main()
        assert not statuses and not locks
        return
    ci_certify.main()
    assert locks == ["lock", "unlock"]
    assert [(s["context"], s["state"]) for s in statuses] == [
        ("local-ci/macos/mimalloc/build", "pending"),
        ("local-ci/macos/mimalloc/build", "success"),
        ("local-ci/macos-arm64", "pending"),
        ("local-ci/macos-arm64", "success"),
    ]
    assert "19233 pytest" in statuses[-1]["description"]
    assert statuses[-1]["target_url"].endswith(
        f"/compare/{remote_pr['base']['sha']}...{sha}"
    )
