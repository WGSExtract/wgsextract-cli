"""Token-free worker; only the SSH controller publishes GitHub statuses."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

if __package__ in {None, ""}:
    # Keep the checkout behind the standard library under isolated Python.
    sys.path.append(str(Path(__file__).resolve().parents[1]))

from scripts.ci_certifications import (  # noqa: E402
    MACOS_PR_LAYERS,
    RELEASE_MACOS,
    CertificationTestFailure,
)
from scripts.ci_certify import (  # noqa: E402
    generic_commands,
    git,
    head_selection,
    host_platform,
    platform_commands,
    required_environments,
    run_layer_result,
    run_release_suite,
)
from scripts.ci_certify_inputs import (  # noqa: E402
    validate_environments,
    validate_host_prerequisites,
    validate_reference,
)
from scripts.ci_certify_ssh import RESULT  # noqa: E402
from scripts.ci_changes import setup_checks  # noqa: E402


def verify_checkout(sha: str, expected_platform: str) -> str:
    head = git("rev-parse", "HEAD")
    if head != sha or git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Remote checkout is dirty or HEAD changed")
    if host_platform() != expected_platform:
        raise ValueError(f"Remote machine is not {expected_platform}")
    if shutil.disk_usage(Path.cwd()).free < 26 * 1024**3:
        raise ValueError("Remote disk reserve: keep at least 25 GiB free")
    return head


def execute(
    sha: str,
    base: str,
    name: str,
    platform: str,
    workers: int | None,
    *,
    prepared_only: bool = False,
) -> tuple[int, int]:
    verify_checkout(sha, platform)
    head = head_selection(base, sha, platform)
    cli, targets = head.cli, head.platform_targets
    needs_reference = (
        name != "generic"
        and cli
        and bool(targets)
        and platform in {"linux-x64", "macos-arm64", "macos-x64"}
    )
    if name != "generic" and (
        targets or (platform == "linux-x64" and head.optional_tests)
    ):
        validate_host_prerequisites(reference=prepared_only and needs_reference)
    environments = required_environments(
        name, platform, cli, targets, optional_tests=head.optional_tests
    )
    setup = ["pixi", "run", "--no-install", "python", "scripts/ci_certify_setup.py"]
    for environment in environments:
        setup += ["-e", environment]
    try:
        validate_environments(environments)
    except ValueError:
        if prepared_only:
            raise
        subprocess.run(setup, check=True, stdin=subprocess.DEVNULL)
        validate_environments(environments)
    if needs_reference:
        try:
            validate_reference()
        except ValueError:
            if prepared_only:
                raise
            subprocess.run(
                [*setup, "--reference"], check=True, stdin=subprocess.DEVNULL
            )
    verify_checkout(sha, platform)
    commands = (
        generic_commands(head)
        if name == "generic"
        else platform_commands(
            platform,
            targets,
            not cli,
            optional_tests=head.optional_tests,
            setup_selected=setup_checks(head.paths),
        )
    )
    outcome = run_layer_result(
        name, commands, sha, workers, stream_output=True, clean_pytest_env=True
    )
    verify_checkout(sha, platform)
    return outcome.pytest_count, outcome.duration_s


# Capability marker read by newer bootstraps before invoking historical heads.
AUTO_WORKERS_PROTOCOL = 1


def main() -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("sha", "base", "layer", "platform"):
        parser.add_argument(argument)
    parser.add_argument(
        "workers", type=lambda value: None if value == "auto" else int(value)
    )
    parser.add_argument("--prepared-only", action="store_true")
    parser.add_argument("--release", action="store_true")
    parser.add_argument("--weights-url", default="")
    args = parser.parse_args()
    sha, base, name, platform = args.sha, args.base, args.layer, args.platform
    result: dict[str, str | int | bool] = {
        "sha_before": "",
        "sha_after": "",
        "base": base,
        "platform": host_platform(),
        "layer": name,
        "state": "error",
    }
    code = 2
    try:
        result["sha_before"] = verify_checkout(sha, platform)
        if args.release:
            from scripts.ci_certify_macos import run_macos_build_gate

            if platform != RELEASE_MACOS or base != sha:
                raise ValueError(
                    "Remote release certification requires native macOS ARM64"
                )
            result["release"] = True
            if name == RELEASE_MACOS:
                summary, _ = run_release_suite(sha, args.workers, stream_output=True)
            else:
                summary, _ = run_macos_build_gate(
                    sha,
                    name,
                    args.workers,
                    weights_url=args.weights_url,
                    stream_output=True,
                )
            result["summary"] = summary
        elif name in MACOS_PR_LAYERS.values():
            from scripts.ci_macos_pr_build import run_build

            result["artifact"] = run_build(sha, name.split("/")[1])
        else:
            if name not in {platform, "generic"}:
                raise ValueError(f"Unsupported remote layer {name}")
            pytest_count, duration_s = execute(
                sha,
                base,
                name,
                platform,
                args.workers,
                prepared_only=args.prepared_only,
            )
            result["pytest_count"] = pytest_count
            result["duration_s"] = duration_s
        result["state"], code = "success", 0
    except CertificationTestFailure as error:
        print(error, flush=True)
        result["state"], code = "failure", 1
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Remote certification refused: {error}", flush=True)
    finally:
        try:
            result["sha_after"] = verify_checkout(sha, platform)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(error, flush=True)
            result["state"], code = "error", 2
        print(RESULT + json.dumps(result), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
