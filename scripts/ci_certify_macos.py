"""Run and attest the macOS release build gates without publishing packages."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from base64 import b64decode
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from scripts.ci_certifications import RELEASE_MACOS, gh_api, publish_certification
from scripts.ci_certify import host_platform, run_layer
from scripts.ci_certify_hosts import RemoteHost
from scripts.ci_certify_inputs import digest
from scripts.ci_certify_remote import CertificationInterrupted, remote_release_layer
from scripts.ci_certify_ssh import RemoteStillRunning
from scripts.ci_release_gate import (
    MACOS_BUILD_GATES,
    build_input_hashes,
    build_run_is_first_party_success,
    certified_build_gates,
    macos_build_description,
    satisfied_build_gates,
)

DEEPVARIANT_GATE = "macos_deepvariant.yml"
WEIGHTS_PIN = Path("native/deepvariant/weights-sha256.txt")
WEIGHTS_ASSET = r"wgse-deepvariant-weights-[0-9.]+-wgs\.tar\.gz"
WEIGHTS_URL = (
    r"https://github\.com/WGSExtract/wgsextract-cli/releases/download/"
    rf"(?P<tag>macos-deepvariant-[0-9]+)/{WEIGHTS_ASSET}"
)


def deepvariant_conversion_inputs(repository: str, commit: str) -> tuple[str, str]:
    contents = f"repos/{repository}/contents"
    converter = gh_api(f"{contents}/native/deepvariant/convert_weights.py?ref={commit}")
    converter_blob = converter.get("sha") if isinstance(converter, dict) else None
    if (
        not isinstance(converter_blob, str)
        or converter.get("type") != "file"
        or not re.fullmatch(r"[0-9a-f]{40}", converter_blob)
    ):
        raise ValueError(f"Cannot verify the DeepVariant converter at {commit}")
    workflow = gh_api(f"{contents}/.github/workflows/{DEEPVARIANT_GATE}?ref={commit}")
    content = workflow.get("content") if isinstance(workflow, dict) else None
    if (
        not isinstance(content, str)
        or workflow.get("type") != "file"
        or workflow.get("encoding") != "base64"
    ):
        raise ValueError(f"Cannot read the DeepVariant workflow at {commit}")
    source = b64decode("".join(content.split()), validate=True).decode("utf-8")
    images = re.findall(r"(?m)^[ \t]*DEEPVARIANT_IMAGE:[ \t]*([^\n]+)$", source)
    if len(images) != 1 or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", images[0]):
        raise ValueError(f"Cannot verify the pinned DeepVariant image at {commit}")
    return converter_blob, images[0]


def deepvariant_weights_url(repository: str, sha: str) -> str:
    releases = gh_api(f"repos/{repository}/releases?per_page=100")
    for release in releases:
        if release.get("draft") or not release["tag_name"].startswith(
            "macos-deepvariant-"
        ):
            continue
        assets = [
            asset["browser_download_url"]
            for asset in release["assets"]
            if re.fullmatch(WEIGHTS_ASSET, asset["name"])
        ]
        asset = re.fullmatch(WEIGHTS_URL, assets[0]) if len(assets) == 1 else None
        if asset is None or asset["tag"] != release["tag_name"]:
            break
        # A release's target_commitish can be a branch, not the artifact's source.
        builds = re.findall(
            rf"(?m)^Built from native/deepvariant at ([0-9a-f]{{40}}) by "
            rf"https://github\.com/{re.escape(repository)}/actions/runs/([0-9]+)\.$",
            str(release.get("body")),
        )
        if len(builds) != 1:
            raise ValueError("No unique build provenance for the published WGS weights")
        built_sha, run_id = builds[0]
        run = gh_api(f"repos/{repository}/actions/runs/{run_id}")
        if not build_run_is_first_party_success(repository, DEEPVARIANT_GATE, run) or (
            run["head_sha"] != built_sha or str(run["id"]) != run_id
        ):
            raise ValueError(
                "Cannot verify the hosted build of the published WGS weights"
            )
        if deepvariant_conversion_inputs(
            repository, sha
        ) != deepvariant_conversion_inputs(repository, built_sha):
            raise ValueError(
                "DeepVariant converter or pinned image differs from the published WGS weights build"
            )
        return asset[0]
    raise ValueError(
        "No unique WGS weights asset in the last macOS DeepVariant release"
    )


def extract_deepvariant_weights(
    archive: Path, directory: Path, asset_folder: str
) -> None:
    pins = {}
    for line in WEIGHTS_PIN.read_text(encoding="utf-8").splitlines():
        expected, _, name = line.partition("  ")
        if re.fullmatch(r"wgs\.dvw|wgs_small_weights/[a-zA-Z0-9_]+\.npy", name):
            if not re.fullmatch(r"[0-9a-f]{64}", expected) or name in pins:
                raise ValueError(f"Invalid WGS weight pin: {line}")
            pins[name] = expected
    if not pins:
        raise ValueError("No pinned WGS weights")
    try:
        with tarfile.open(archive, "r:gz") as packed:
            for name, expected in pins.items():
                members = [
                    m for m in packed.getmembers() if m.name == f"{asset_folder}/{name}"
                ]
                if len(members) != 1 or not members[0].isfile():
                    raise ValueError(f"Missing or nonregular WGS weight: {name}")
                source = packed.extractfile(members[0])
                if source is None:
                    raise ValueError(f"Unreadable WGS weight: {name}")
                target = directory / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with source, target.open("xb") as out:
                    shutil.copyfileobj(source, out)
                if digest(target) != expected:
                    raise ValueError(f"SHA-256 mismatch for WGS weight: {name}")
                print(f"Verified WGS weight: {name}", flush=True)
    except tarfile.TarError as error:
        raise ValueError(f"Invalid DeepVariant weights archive: {error}") from error


def run_macos_build_gate(
    sha: str,
    workflow: str,
    workers: int | None,
    *,
    weights_url: str = "",
    stream_output: bool = False,
) -> tuple[str, str]:
    if host_platform() != RELEASE_MACOS or workflow not in MACOS_BUILD_GATES:
        raise ValueError("Expected a macOS ARM64 release build gate")
    name = workflow.removesuffix(".yml")
    directory = Path("out/certify", sha, name).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as work:
        output = Path(work)
        script = f"scripts/macos-build/{name.removeprefix('macos_')}.sh"
        command = ["bash", script, work, str(workers or 4)]
        if workflow == DEEPVARIANT_GATE:
            if not shutil.which("samtools"):
                raise ValueError(
                    "The macOS DeepVariant smoke test needs samtools on PATH"
                )
            if not re.fullmatch(WEIGHTS_URL, weights_url):
                raise ValueError(
                    "Expected a public macOS DeepVariant WGS weights release asset"
                )
            print(f"Downloading pinned weights from {weights_url}", flush=True)
            archive = output / "weights.tar.gz"
            subprocess.run(
                [
                    "curl",
                    "-fLsS",
                    "--max-time",
                    "300",
                    "--output",
                    str(archive),
                    weights_url,
                ],
                check=True,
            )
            weights = output / "weights"
            folder = Path(urlsplit(weights_url).path).name.removesuffix(".tar.gz")
            extract_deepvariant_weights(archive, weights, folder)
            command.append(str(weights))
        _, log = run_layer(name, [command], sha, workers, stream_output=stream_output)
        minos = ",".join(
            (output / "minos.txt").read_text(encoding="utf-8").splitlines()
        )
    return minos, log


def certify_macos_build_gates(
    repository: str,
    sha: str,
    workers: int | None,
    verify_tag: Callable[[], None],
    *,
    host: RemoteHost | None = None,
) -> bool:
    hashes = build_input_hashes(repository, sha)
    certified = certified_build_gates(repository, sha, hashes)
    reused = satisfied_build_gates(
        repository,
        {name: value for name, value in hashes.items() if name not in certified},
    )
    all_ok = True
    for workflow in MACOS_BUILD_GATES:
        if workflow in certified:
            print(
                f"Skipping {workflow}: valid exact-tag status for sha256:{hashes[workflow]}"
            )
            continue
        if workflow in reused:
            print(
                f"Skipping {workflow}: successful run {reused[workflow]} with sha256:{hashes[workflow]}"
            )
            continue
        if workflow not in hashes:
            print(
                f"{workflow}: can't prove its input hash; hosted CI covers this gate",
                file=sys.stderr,
            )
            all_ok = False
            continue

        def operation(workflow: str = workflow) -> tuple[str, str]:
            weights_url = (
                deepvariant_weights_url(repository, sha)
                if workflow == DEEPVARIANT_GATE
                else ""
            )
            if host:
                minos, log = remote_release_layer(
                    sha, workflow, workers, host, weights_url=weights_url
                )
            else:
                minos, log = run_macos_build_gate(
                    sha, workflow, workers, weights_url=weights_url
                )
            verify_tag()
            return macos_build_description(workflow, hashes[workflow], minos), log

        try:
            name = workflow.removesuffix(".yml")
            summary, log = publish_certification(repository, sha, name, operation)
            print(f"{name}: {summary} (log {log})", flush=True)
        except (RemoteStillRunning, CertificationInterrupted):
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            all_ok = False
            print(
                f"{workflow}: not certified ({error}); hosted CI covers this gate",
                file=sys.stderr,
            )
    return all_ok
