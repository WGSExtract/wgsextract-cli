"""Promote reviewed macOS aligner packages without rebuilding or executing them."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tarfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

REPOSITORY = "WGSExtract/wgsextract-cli"
WORKFLOW = ".github/workflows/macos_aligners.yml"
SHA256 = re.compile(r"[0-9a-f]{64}")
PACKAGE = re.compile(
    r"(wgse-bwa|wgse-bwa-mem2|wgse-bwa-mem3|wgse-minimap2)-"
    r"[0-9]+\.[0-9]+\.[0-9]+-(macos-arm64\.tar\.gz|osxarm64_wgse_0\.conda)"
)
RELEASE_CONTEXT = (
    "Apple Silicon (macOS 13+, arm64) rebuilds of BWA 0.7.19, BWA-MEM2 2.3, "
    "bwa-mem3 0.16.0 and minimap2 2.31. The conda packages contain the same "
    "binaries as the standalone archives. wgse-bwa-mem2 is standalone only.\n"
    "All align on the CPU by default. The EXPERIMENTAL --metal flags offload "
    "seeding, locate, seed extension and mate rescue (wgse-bwa), seeding, seed "
    "extension and mate rescue (wgse-bwa-mem2), seeding and seed extension "
    "(wgse-bwa-mem3), or base-level gap fills of long reads (wgse-minimap2) "
    "to the GPU."
)
FAMILY = {
    (tool, suffix)
    for tool in ("wgse-bwa", "wgse-bwa-mem2", "wgse-bwa-mem3", "wgse-minimap2")
    for suffix in ("macos-arm64.tar.gz", "osxarm64_wgse_0.conda")
    if (tool, suffix) != ("wgse-bwa-mem2", "osxarm64_wgse_0.conda")
}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def api(endpoint: str, *, pages: bool = False) -> Any:
    command = ["gh", "api", f"repos/{REPOSITORY}/{endpoint}"]
    if pages:
        command += ["--paginate", "--slurp"]
    result = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    return json.loads(result.stdout)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_approval(path: Path) -> dict[str, Any]:
    require(
        re.fullmatch(
            r"packaging/macos-aligners/promotions/[a-z0-9-]+\.json", path.as_posix()
        )
        is not None,
        "Approval must be a reviewed promotions JSON in this checkout",
    )
    require(not path.is_symlink(), "Approval must not be a symlink")
    approval: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    require(approval.get("schema") == 1, "Unsupported approval schema")
    require(approval.get("repository") == REPOSITORY, "Wrong approval repository")
    require(
        re.fullmatch(r"macos-aligners-[1-9][0-9]*", approval["tag"]) is not None,
        "Invalid release tag",
    )
    require(
        re.fullmatch(r"[0-9a-f]{40}", approval["source_sha"]) is not None,
        "Invalid source SHA",
    )
    for key in ("run_id", "run_attempt", "artifact_id"):
        require(type(approval[key]) is int and approval[key] > 0, f"Invalid {key}")
    require(
        SHA256.fullmatch(approval["artifact_sha256"]) is not None,
        "Invalid archive digest",
    )
    packages = approval["packages"]
    require(
        isinstance(packages, dict) and len(packages) == 7,
        "Expected seven approved packages",
    )
    family = set()
    for name, sha in packages.items():
        match = PACKAGE.fullmatch(name)
        require(match is not None, f"Invalid package name: {name}")
        assert match is not None
        family.add(match.groups())
        require(SHA256.fullmatch(sha) is not None, f"Invalid digest: {name}")
    require(family == FAMILY, "Incomplete or duplicate aligner family")
    qualification = approval["qualification"]
    bwa_conda = next(
        name
        for name in packages
        if name.startswith("wgse-bwa-")
        and name.endswith(".conda")
        and not name.startswith("wgse-bwa-mem")
    )
    require(
        qualification["bwa_conda_sha256"] == packages[bwa_conda],
        "Qualification does not cover the approved BWA conda package",
    )
    require(
        SHA256.fullmatch(qualification["bwa_executable_sha256"]) is not None,
        "Invalid qualified executable digest",
    )
    # These are reviewed evidence references, not an automated scientific verdict.
    for key in (
        "cpu_comparison",
        "metal_comparison",
        "conda_path_gate",
        "owner_approval",
    ):
        require(
            isinstance(qualification[key], str)
            and qualification[key].startswith("https://")
            and not any(character.isspace() for character in qualification[key]),
            f"Missing qualification reference: {key}",
        )
    require(
        isinstance(approval["release_notes"], str)
        and bool(approval["release_notes"].strip()),
        "Missing reviewed release notes",
    )
    return approval


def validate_origin(approval: dict[str, Any], reviewed_sha: str) -> None:
    run = api(f"actions/runs/{approval['run_id']}")
    workflow = api("actions/workflows/macos_aligners.yml")
    require(
        run.get("id") == approval["run_id"]
        and run.get("run_attempt") == approval["run_attempt"]
        and run.get("workflow_id") == workflow["id"]
        and run.get("path") == WORKFLOW
        and run.get("event") == "workflow_dispatch"
        and run.get("head_branch") == "main"
        and run.get("head_sha") == approval["source_sha"]
        and (run.get("repository") or {}).get("full_name") == REPOSITORY
        and (run.get("head_repository") or {}).get("full_name") == REPOSITORY
        and run.get("status") == "completed"
        and run.get("conclusion") == "success",
        "Source must be the approved successful main dispatch in this repository",
    )
    comparison = api(f"compare/{approval['source_sha']}...{reviewed_sha}")
    require(
        comparison.get("status") in {"ahead", "identical"},
        "Source is not an ancestor of reviewed main",
    )
    artifact = api(f"actions/artifacts/{approval['artifact_id']}")
    require(
        artifact.get("id") == approval["artifact_id"]
        and artifact.get("name") == "macos-aligners"
        and artifact.get("expired") is False
        and artifact.get("digest") == f"sha256:{approval['artifact_sha256']}"
        and (artifact.get("workflow_run") or {}).get("id") == approval["run_id"]
        and (artifact.get("workflow_run") or {}).get("head_sha")
        == approval["source_sha"],
        "Artifact identity or digest does not match the approval",
    )
    created = datetime.fromisoformat(artifact["created_at"])
    require(
        datetime.fromisoformat(run["run_started_at"])
        <= created
        <= datetime.fromisoformat(run["updated_at"]),
        "Artifact was not created in the approved run attempt",
    )


def unpack(archive: Path, directory: Path, approval: dict[str, Any]) -> None:
    require(
        digest(archive) == approval["artifact_sha256"],
        "Downloaded archive digest mismatch",
    )
    packages = approval["packages"]
    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        require(
            len(entries) == len(packages)
            and {entry.filename for entry in entries} == set(packages),
            "Archive must contain exactly the approved flat package set",
        )
        directory.mkdir(parents=True, exist_ok=False)
        for entry in entries:
            # Never extract paths or permissions from the ZIP and never run a package.
            target = directory / entry.filename
            with bundle.open(entry) as source, target.open("xb") as dest:
                while chunk := source.read(1024 * 1024):
                    dest.write(chunk)
    verify_packages(directory, approval)


def verify_packages(directory: Path, approval: dict[str, Any]) -> None:
    require(
        {path.name for path in directory.iterdir()} == set(approval["packages"]),
        "Package set mismatch",
    )
    for name, sha in approval["packages"].items():
        path = directory / name
        require(
            path.is_file() and not path.is_symlink(), f"Not a regular package: {name}"
        )
        require(digest(path) == sha, f"Package digest mismatch: {name}")
    bwa_tarball = next(
        name
        for name in approval["packages"]
        if name.startswith("wgse-bwa-")
        and name.endswith(".tar.gz")
        and not name.startswith("wgse-bwa-mem")
    )
    executable = f"{bwa_tarball.removesuffix('.tar.gz')}/bin/wgse-bwa"
    with tarfile.open(directory / bwa_tarball, "r:gz") as archive:
        matches = [member for member in archive if member.name == executable]
        require(
            len(matches) == 1 and matches[0].isfile(),
            "Expected one regular BWA executable in the tarball",
        )
        stream = archive.extractfile(matches[0])
        require(stream is not None, "Missing BWA executable bytes")
        assert stream is not None
        executable_digest = hashlib.sha256()
        with stream:
            while chunk := stream.read(1024 * 1024):
                executable_digest.update(chunk)
        require(
            executable_digest.hexdigest()
            == approval["qualification"]["bwa_executable_sha256"],
            "BWA executable digest mismatch",
        )


def check_unused(approval: dict[str, Any]) -> None:
    tag = approval["tag"]
    refs = api(f"git/matching-refs/tags/{tag}")
    require(
        not any(ref["ref"] == f"refs/tags/{tag}" for ref in refs),
        "Release tag already exists",
    )
    for page in api("releases?per_page=100", pages=True):
        for release in page:
            require(release["tag_name"] != tag, "Release already exists")
            require(
                not (
                    {asset["name"] for asset in release["assets"]}
                    & approval["packages"].keys()
                ),
                "A package filename has already been published",
            )


def publish(directory: Path, approval: dict[str, Any], reviewed_sha: str) -> None:
    packages = directory / "packages"
    verify_packages(packages, approval)
    check_unused(approval)
    run_url = f"https://github.com/{REPOSITORY}/actions/runs/{approval['run_id']}/attempts/{approval['run_attempt']}"
    notes = [
        RELEASE_CONTEXT,
        f"See https://github.com/{REPOSITORY}/blob/{approval['source_sha']}/native/README.md "
        "for usage, benchmarks and licences.",
        "",
        approval["release_notes"].rstrip(),
        f"Built from {approval['source_sha']} by {run_url}.",
        f"Promoted without rebuilding; approval reviewed at {reviewed_sha}.",
        f"Source artifact {approval['artifact_id']}, ZIP SHA-256: `{approval['artifact_sha256']}`.",
        "",
        "| Asset | SHA-256 |",
        "| --- | --- |",
        *(
            f"| {name} | `{sha}` |"
            for name, sha in sorted(approval["packages"].items())
        ),
        "",
        "Qualification references (BWA only):",
        *(f"- {key}: {value}" for key, value in approval["qualification"].items()),
    ]
    notes_path = directory / "notes.md"
    notes_path.write_text("\n".join(notes) + "\n", encoding="utf-8")
    # Create-only ref API closes the check/create race for the source target.
    # A failure after this point leaves the tag for explicit owner recovery.
    subprocess.run(
        [
            "gh",
            "api",
            f"repos/{REPOSITORY}/git/refs",
            "--method",
            "POST",
            "-f",
            f"ref=refs/tags/{approval['tag']}",
            "-f",
            f"sha={approval['source_sha']}",
        ],
        check=True,
        timeout=120,
    )
    subprocess.run(
        [
            "gh",
            "release",
            "create",
            approval["tag"],
            *(str(packages / name) for name in sorted(approval["packages"])),
            "--repo",
            REPOSITORY,
            "--verify-tag",
            "--title",
            f"macOS aligners {approval['tag']}",
            "--notes-file",
            str(notes_path),
            "--prerelease",
            "--latest=false",
        ],
        check=True,
        timeout=120,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "publish"))
    parser.add_argument("--approval", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    require(
        os.environ.get("GITHUB_REPOSITORY") == REPOSITORY
        and os.environ.get("GITHUB_REF") == "refs/heads/main"
        and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch",
        "Promotion requires a main workflow_dispatch in the canonical repository",
    )
    reviewed_sha = os.environ["GITHUB_SHA"]
    approval = load_approval(args.approval)
    if args.mode == "prepare":
        validate_origin(approval, reviewed_sha)
        check_unused(approval)
        args.directory.mkdir(parents=True, exist_ok=False)
        archive = args.directory / "artifact.zip"
        with archive.open("xb") as stream:
            subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{REPOSITORY}/actions/artifacts/{approval['artifact_id']}/zip",
                ],
                stdout=stream,
                check=True,
                timeout=120,
            )
        unpack(archive, args.directory / "packages", approval)
    else:
        publish(args.directory, approval, reviewed_sha)


if __name__ == "__main__":
    main()
