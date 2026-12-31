"""Exact macOS artifact promotion: provenance, package identity and no rebuild."""

import gzip
import hashlib
import io
import json
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import macos_aligner_promotion as promotion

ROOT = Path(__file__).resolve().parents[1]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def package_bytes(tool: str, suffix: str) -> bytes:
    if tool != "wgse-bwa" or suffix != "macos-arm64.tar.gz":
        return f"{tool}-{suffix}".encode()
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        member = tarfile.TarInfo("wgse-bwa-1.2.3-macos-arm64/bin/wgse-bwa")
        member.size = len(b"synthetic bwa")
        archive.addfile(member, io.BytesIO(b"synthetic bwa"))
    # A fixed gzip timestamp keeps this synthetic package's digest reproducible.
    return gzip.compress(output.getvalue(), mtime=0)


@pytest.fixture
def approval() -> dict[str, Any]:
    packages = {
        f"{tool}-1.2.3-{suffix}": sha(package_bytes(tool, suffix))
        for tool, suffix in promotion.FAMILY
    }
    return {
        "schema": 1,
        "repository": promotion.REPOSITORY,
        "tag": "macos-aligners-99",
        "source_sha": "a" * 40,
        "run_id": 100,
        "run_attempt": 2,
        "artifact_id": 200,
        "artifact_sha256": "b" * 64,
        "packages": packages,
        "release_notes": (
            "Synthetic promotion fixture, not a release approval. MEM2 0.5.5 has "
            "a known path-limit defect (#3248); the real candidate must be a new "
            "main build after the 0.5.6 correction lands."
        ),
        "qualification": {
            "bwa_conda_sha256": packages["wgse-bwa-1.2.3-osxarm64_wgse_0.conda"],
            "bwa_executable_sha256": sha(b"synthetic bwa"),
            **{
                key: f"https://example.org/evidence/{key}"
                for key in (
                    "cpu_comparison",
                    "metal_comparison",
                    "conda_path_gate",
                    "owner_approval",
                )
            },
        },
    }


def write_packages(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for tool, suffix in promotion.FAMILY:
        (directory / f"{tool}-1.2.3-{suffix}").write_bytes(package_bytes(tool, suffix))


@pytest.fixture
def source_api(
    approval: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    responses = {
        "actions/runs/100": {
            "id": 100,
            "run_attempt": 2,
            "workflow_id": 300,
            "path": promotion.WORKFLOW,
            "event": "workflow_dispatch",
            "head_branch": "main",
            "head_sha": approval["source_sha"],
            "repository": {"full_name": promotion.REPOSITORY},
            "head_repository": {"full_name": promotion.REPOSITORY},
            "status": "completed",
            "conclusion": "success",
            "run_started_at": "2026-12-31T01:00:00Z",
            "updated_at": "2026-12-31T02:00:00Z",
        },
        "actions/workflows/macos_aligners.yml": {"id": 300},
        f"compare/{approval['source_sha']}...{'d' * 40}": {"status": "ahead"},
        "actions/artifacts/200": {
            "id": 200,
            "name": "macos-aligners",
            "expired": False,
            "digest": f"sha256:{approval['artifact_sha256']}",
            "workflow_run": {"id": 100, "head_sha": approval["source_sha"]},
            "created_at": "2026-12-31T01:30:00Z",
        },
        "git/matching-refs/tags/macos-aligners-99": [],
        "releases?per_page=100": [[]],
    }
    monkeypatch.setattr(
        promotion, "api", lambda endpoint, **kwargs: responses[endpoint]
    )
    return responses


def test_approval_binds_qualification_to_conda_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approval: dict[str, Any]
) -> None:
    monkeypatch.chdir(tmp_path)
    path = Path("packaging/macos-aligners/promotions/candidate.json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(approval), encoding="utf-8")
    assert promotion.load_approval(path) == approval
    approval["qualification"]["bwa_conda_sha256"] = "f" * 64
    path.write_text(json.dumps(approval), encoding="utf-8")
    with pytest.raises(ValueError, match="does not cover"):
        promotion.load_approval(path)


def test_origin_accepts_only_completed_reviewed_source(
    approval: dict[str, Any], source_api: dict[str, Any]
) -> None:
    promotion.validate_origin(approval, "d" * 40)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("event", "pull_request"),
        ("head_branch", "topic/unreviewed"),
        ("path", ".github/workflows/other.yml"),
        ("head_sha", "e" * 40),
        ("workflow_id", 301),
        ("run_attempt", 3),
        ("id", 101),
        ("repository", {"full_name": "fork/repo"}),
        ("head_repository", {"full_name": "fork/repo"}),
        ("status", "in_progress"),
        ("conclusion", "failure"),
    ],
)
def test_origin_rejects_untrusted_runs(
    approval: dict[str, Any], source_api: dict[str, Any], key: str, value: Any
) -> None:
    source_api["actions/runs/100"][key] = value
    with pytest.raises(ValueError, match="approved successful main dispatch"):
        promotion.validate_origin(approval, "d" * 40)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("id", 201),
        ("name", "other"),
        ("expired", True),
        ("digest", "sha256:" + "f" * 64),
        ("digest", None),
        ("workflow_run", {"id": 101, "head_sha": "a" * 40}),
        ("created_at", "2026-12-30T01:30:00Z"),
    ],
)
def test_origin_rejects_wrong_or_stale_artifact(
    approval: dict[str, Any], source_api: dict[str, Any], key: str, value: Any
) -> None:
    source_api["actions/artifacts/200"][key] = value
    with pytest.raises(ValueError, match="Artifact"):
        promotion.validate_origin(approval, "d" * 40)


def test_source_must_be_ancestor_of_reviewed_main(
    approval: dict[str, Any], source_api: dict[str, Any]
) -> None:
    source_api[f"compare/{approval['source_sha']}...{'d' * 40}"]["status"] = "diverged"
    with pytest.raises(ValueError, match="ancestor"):
        promotion.validate_origin(approval, "d" * 40)


@pytest.mark.parametrize(
    "damage", ["none", "archive", "package", "extra", "traversal", "duplicate"]
)
def test_unpack_checks_zip_and_exact_package_set(
    tmp_path: Path, approval: dict[str, Any], damage: str
) -> None:
    archive = tmp_path / "candidate.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for tool, suffix in promotion.FAMILY:
            name = f"{tool}-1.2.3-{suffix}"
            bundle.writestr(
                name, b"changed" if damage == "package" else package_bytes(tool, suffix)
            )
        if damage in {"extra", "traversal"}:
            bundle.writestr(
                "../escape" if damage == "traversal" else "extra.conda", b"extra"
            )
        if damage == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate name"):
                bundle.writestr(name, b"duplicate")
    approval["artifact_sha256"] = promotion.digest(archive)
    if damage == "archive":
        archive.write_bytes(archive.read_bytes() + b"changed")
    dest = tmp_path / "packages"
    if damage == "none":
        promotion.unpack(archive, dest, approval)
        assert {
            path.name: promotion.digest(path) for path in dest.iterdir()
        } == approval["packages"]
    else:
        with pytest.raises(
            ValueError, match="digest mismatch|approved flat package set"
        ):
            promotion.unpack(archive, dest, approval)
        assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("collision", ["tag", "release", "asset"])
def test_unused_checks_all_releases(
    approval: dict[str, Any], source_api: dict[str, Any], collision: str
) -> None:
    if collision == "tag":
        source_api["git/matching-refs/tags/macos-aligners-99"] = [
            {"ref": "refs/tags/macos-aligners-99"}
        ]
    else:
        source_api["releases?per_page=100"] = [
            [],
            [
                {
                    "tag_name": approval["tag"] if collision == "release" else "old",
                    "assets": [{"name": next(iter(approval["packages"]))}]
                    if collision == "asset"
                    else [],
                }
            ],
        ]
    with pytest.raises(ValueError, match="already"):
        promotion.check_unused(approval)


@pytest.mark.parametrize("tamper", [False, True])
def test_publish_rechecks_bytes_without_building(
    tmp_path: Path,
    approval: dict[str, Any],
    source_api: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tamper: bool,
) -> None:
    write_packages(tmp_path / "packages")
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(promotion.subprocess, "run", run)
    if tamper:
        next((tmp_path / "packages").iterdir()).write_bytes(b"tampered")
        with pytest.raises(ValueError, match="Package digest mismatch"):
            promotion.publish(tmp_path, approval, "d" * 40)
        assert commands == []
    else:
        promotion.publish(tmp_path, approval, "d" * 40)
        assert len(commands) == 2
        tag_command, command = commands
        assert tag_command[:2] == ["gh", "api"]
        assert {
            f"sha={approval['source_sha']}",
            f"ref=refs/tags/{approval['tag']}",
            "POST",
        } <= set(tag_command)
        assert command[:3] == ["gh", "release", "create"]
        assert {"--prerelease", "--latest=false", "--verify-tag"} <= set(command)
        notes = (tmp_path / "notes.md").read_text(encoding="utf-8")
        assert "runs/100/attempts/2" in notes
        assert approval["artifact_sha256"] in notes
        assert promotion.RELEASE_CONTEXT in notes
        assert "BWA 0.7.19, BWA-MEM2 2.3" in notes
        assert "EXPERIMENTAL --metal" in notes
        assert f"/blob/{approval['source_sha']}/native/README.md" in notes
        assert "licences" in notes
        assert approval["qualification"]["bwa_executable_sha256"] in notes
        for digest in approval["packages"].values():
            assert digest in notes


def test_workflow_separates_read_validation_and_same_run_publish() -> None:
    build = yaml.safe_load((ROOT / promotion.WORKFLOW).read_text(encoding="utf-8"))
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/macos_aligner_promotion.yml").read_text(
            encoding="utf-8"
        )
    )
    assert set(build["jobs"]) == {"build"}
    jobs = workflow["jobs"]
    assert jobs["validate"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["publish"]["permissions"] == {"contents": "write"}
    assert jobs["publish"]["needs"] == "validate"
    assert "refs/heads/main" in jobs["validate"]["if"]
    download = next(
        step
        for step in jobs["publish"]["steps"]
        if step.get("uses", "").startswith("actions/download-artifact@")
    )
    assert download["with"] == {
        "name": "verified-macos-aligners",
        "path": "out/promotion/packages",
    }


@pytest.mark.parametrize(
    "damage", ["missing", "extra", "traversal", "no-evidence", "bad-tag", "bad-hash"]
)
def test_receipt_rejects_incomplete_or_unsafe_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    approval: dict[str, Any],
    damage: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    path = Path("packaging/macos-aligners/promotions/candidate.json")
    path.parent.mkdir(parents=True)
    name = next(iter(approval["packages"]))
    if damage == "missing":
        del approval["packages"][name]
    elif damage == "extra":
        approval["packages"]["extra.conda"] = "f" * 64
    elif damage == "traversal":
        approval["packages"]["../" + name] = approval["packages"].pop(name)
    elif damage == "no-evidence":
        approval["qualification"]["metal_comparison"] = ""
    elif damage == "bad-tag":
        approval["tag"] = "v1.2.3"
    else:
        approval["artifact_sha256"] = "not-a-digest"
    path.write_text(json.dumps(approval), encoding="utf-8")
    with pytest.raises(
        ValueError, match="Expected seven|Invalid|Missing qualification"
    ):
        promotion.load_approval(path)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("GITHUB_REPOSITORY", "fork/repo"),
        ("GITHUB_REF", "refs/heads/topic"),
        ("GITHUB_EVENT_NAME", "pull_request"),
    ],
)
def test_entrypoint_refuses_untrusted_context_before_reading_receipt(
    monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    for name, default in {
        "GITHUB_REPOSITORY": promotion.REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
    }.items():
        monkeypatch.setenv(name, default)
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        "sys.argv",
        [
            "promotion",
            "publish",
            "--approval",
            "missing.json",
            "--directory",
            "out/promotion",
        ],
    )
    with pytest.raises(ValueError, match="canonical repository"):
        promotion.main()


def test_atomic_tag_collision_prevents_release_creation(
    tmp_path: Path,
    approval: dict[str, Any],
    source_api: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_packages(tmp_path / "packages")
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        raise subprocess.CalledProcessError(
            1, command, stderr="Reference already exists"
        )

    monkeypatch.setattr(promotion.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        promotion.publish(tmp_path, approval, "d" * 40)
    assert len(commands) == 1
    assert "POST" in commands[0]
    assert "release" not in commands[0]


def test_publish_refuses_an_unverified_executable_digest(
    tmp_path: Path, approval: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_packages(tmp_path / "packages")
    approval["qualification"]["bwa_executable_sha256"] = sha(b"different executable")

    def unexpected_api(endpoint: str, **kwargs: Any) -> Any:
        pytest.fail(f"Publication must stop before GitHub access: {endpoint}")

    monkeypatch.setattr(promotion, "api", unexpected_api)
    with pytest.raises(ValueError, match="BWA executable digest mismatch"):
        promotion.publish(tmp_path, approval, "d" * 40)


@pytest.mark.parametrize(
    "member_kind", ["missing", "duplicate", "symlink", "hardlink", "directory"]
)
def test_bwa_executable_must_be_a_unique_regular_tar_member(
    tmp_path: Path, approval: dict[str, Any], member_kind: str
) -> None:
    write_packages(tmp_path)
    name = "wgse-bwa-1.2.3-macos-arm64.tar.gz"
    with tarfile.open(tmp_path / name, "w:gz") as archive:
        member = tarfile.TarInfo("wgse-bwa-1.2.3-macos-arm64/bin/wgse-bwa")
        if member_kind == "missing":
            member.name = "other"
        if member_kind in {"symlink", "hardlink", "directory"}:
            member.type = {
                "symlink": tarfile.SYMTYPE,
                "hardlink": tarfile.LNKTYPE,
                "directory": tarfile.DIRTYPE,
            }[member_kind]
            member.linkname = "outside"
        archive.addfile(member)
        if member_kind == "duplicate":
            archive.addfile(member)
    approval["packages"][name] = promotion.digest(tmp_path / name)
    with pytest.raises(ValueError, match="one regular BWA executable"):
        promotion.verify_packages(tmp_path, approval)


def test_create_ref_permission_denial_has_no_fallback(
    tmp_path: Path,
    approval: dict[str, Any],
    source_api: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_packages(tmp_path / "packages")
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        raise subprocess.CalledProcessError(
            1, command, stderr="HTTP 403: Resource not accessible by integration"
        )

    monkeypatch.setattr(promotion.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        promotion.publish(tmp_path, approval, "d" * 40)
    assert len(commands) == 1
    assert "POST" in commands[0]
    assert "release" not in commands[0]
