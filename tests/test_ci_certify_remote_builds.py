"""Remote macOS build evidence is published only for an unchanged build setup."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts.ci_certify_remote import REPOSITORY, certify_remote
from tests.ci_certify_helpers import build_tree
from tests.test_ci_certify_remote import (  # noqa: F401 (fixtures)
    _FakePopen,
    _remote_pr_template,
    remote_pr,
    transport,
)

CI_POLICY = True


def build_transport(
    monkeypatch: pytest.MonkeyPatch,
    pr: dict[str, Any],
    *,
    changed_input: str = "",
    **options: Any,
) -> tuple[list[dict[str, str]], list[str]]:
    """Add the Git tree replies that only build certification requests."""
    recorded = transport(monkeypatch, pr, **options)
    boundary: Any = subprocess.Popen

    def with_trees(command: list[str], *args: Any, **kwargs: Any) -> Any:
        if command[0] == "gh" and "/git/trees/" in command[2]:
            changed = changed_input if pr["head"]["sha"] in command[2] else ""
            return _FakePopen(
                command, stdout_text=json.dumps(build_tree(changed)), **kwargs
            )
        return boundary(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", with_trees)
    return recorded


def certify_builds(pr: dict[str, Any], builds: list[str]) -> None:
    certify_remote(
        REPOSITORY,
        pr,
        pr["head"]["sha"],
        argparse.Namespace(
            platform_only=True,
            generic_only=False,
            remote="mac-fixture",
            remote_config=Path("config.toml"),
            prepared_only=False,
            builds=builds,
            workers=1,
        ),
    )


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
    statuses, locks = build_transport(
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


@pytest.mark.parametrize(
    "changed",
    [
        ".github/actions",
        ".github/workflows/verify-macos-build.yml",
        ".github/workflows/mimalloc.yml",
        "scripts/ci_macos_pr_build.py",
        "scripts/ci_certifications.py",
    ],
)
def test_changed_build_setup_refused_before_lease_or_publication(
    remote_pr: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
) -> None:
    statuses, locks = build_transport(monkeypatch, remote_pr, changed_input=changed)
    with pytest.raises(ValueError, match="use hosted CI for mimalloc"):
        certify_builds(remote_pr, ["mimalloc"])
    assert not locks and not statuses
