#!/usr/bin/env python3
"""Run platform-specific mypy checks concurrently with isolated cache dirs."""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.seed_mypy_cache import seed  # noqa: E402

# Longrun and the resource-usage benchmarks require Unix. Check the real
# system APIs where each tool can run.
PLATFORM_ARGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("linux", ("--platform", "linux", "--cache-dir", ".mypy_cache/linux")),
    ("darwin", ("--platform", "darwin", "--cache-dir", ".mypy_cache/darwin")),
    (
        "win32",
        (
            "--platform",
            "win32",
            "--cache-dir",
            ".mypy_cache/win32",
            "--exclude",
            "^scripts/(longrun|fastq_archive_bench|benchmark_microarray_parallel)[.]py$",
        ),
    ),
)


_FORBIDDEN_OVERRIDES = ("--platform", "--cache-dir")


def validate_extra_args(extra_args: tuple[str, ...]) -> None:
    """Reject caller flags that would collapse isolated platform or cache settings."""
    for arg in extra_args:
        if arg.startswith("@"):
            raise ValueError(
                f"Cannot pass mypy response file {arg!r} when running all platform checks in parallel"
            )
        for flag in _FORBIDDEN_OVERRIDES:
            if arg == flag or arg.startswith(f"{flag}="):
                raise ValueError(
                    f"Cannot override {flag!r} when running all platform checks in parallel"
                )


def _run_platform(
    platform: str, args: tuple[str, ...], extra_args: tuple[str, ...]
) -> tuple[str, int, str, str]:
    completed = subprocess.run(
        [sys.executable, "-m", "mypy", *args, *extra_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return platform, completed.returncode, completed.stdout, completed.stderr


def main(argv: list[str] | None = None) -> int:
    extra_args = tuple(sys.argv[1:] if argv is None else argv)
    try:
        validate_extra_args(extra_args)
    except ValueError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    source = seed(Path.cwd(), [platform for platform, _ in PLATFORM_ARGS])
    if source is not None:
        sys.stderr.write(f"Started from the mypy cache of {source.name}.\n")
    with ThreadPoolExecutor(max_workers=len(PLATFORM_ARGS)) as pool:
        futures = [
            pool.submit(_run_platform, platform, args, extra_args)
            for platform, args in PLATFORM_ARGS
        ]
        results = [future.result() for future in futures]

    exit_code = 0
    for platform, code, stdout, stderr in results:
        if code != 0:
            print(f"::group::mypy --platform {platform} (exit {code})", flush=True)
            if exit_code == 0:
                exit_code = code
        if stdout:
            sys.stdout.write(stdout)
            sys.stdout.flush()
        if stderr:
            sys.stderr.write(stderr)
            sys.stderr.flush()
        if code != 0:
            print("::endgroup::", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
