#!/usr/bin/env python3
"""Check repository development environment readiness."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CHECK_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class CheckResult:
    label: str
    passed: bool
    detail: str = ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quiet", action="store_true", help="Suppress passing check output."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root to check.")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    print_line("Running precheck...", quiet=args.quiet)
    checks = [
        check_command("Node.js", ["node", "--version"], cwd=repo_root),
        check_command("npm", ["npm", "--version"], cwd=repo_root),
        check_npm_dependencies(repo_root),
        check_npm_dependencies(repo_root, "next"),
        check_command(
            "Rust Cargo (Tauri builds)", ["cargo", "--version"], cwd=repo_root
        ),
        check_config_directory(),
    ]
    for check in checks:
        prefix = "OK" if check.passed else "FAIL"
        detail = f" - {check.detail}" if check.detail else ""
        print_line(f"{prefix} {check.label}{detail}", quiet=args.quiet and check.passed)
    if all(check.passed for check in checks):
        print_line("Precheck passed.", quiet=args.quiet)
        return 0
    return 1


def check_command(label: str, command: list[str], *, cwd: Path) -> CheckResult:
    executable = shutil.which(command[0])
    if executable is None:
        return CheckResult(label, False, f"{command[0]} was not found on PATH")
    try:
        result = subprocess.run(
            [executable, *command[1:]],
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=CHECK_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return CheckResult(label, False, f"timed out after {CHECK_TIMEOUT_SECONDS}s")
    except OSError as error:
        return CheckResult(label, False, str(error))
    return CheckResult(label, result.returncode == 0, first_line(result.stdout))


def check_npm_dependencies(repo_root: Path, package: str = "app") -> CheckResult:
    app = repo_root / package
    label = "npm dependencies" if package == "app" else f"npm dependencies ({package})"
    repair = (
        f"From the repository root, run 'npm --prefix gui/{package} ci --include=dev "
        "--include=optional' to install the locked dependencies. Nothing was "
        "installed automatically."
    )
    if shutil.which("npm") is None:
        return CheckResult(label, False, "Install Node.js and ensure npm is on PATH.")
    try:
        manifest = read_package_json(app / "package.json")
        lock = read_package_json(app / "package-lock.json")
        packages = lock.get("packages")
        if not isinstance(packages, dict) or not isinstance(packages.get(""), dict):
            raise ValueError("package-lock.json has no package entries")
        root = packages[""]
        for group in ("dependencies", "devDependencies", "optionalDependencies"):
            required = manifest.get(group, {})
            if not isinstance(required, dict) or required != root.get(group, {}):
                raise ValueError("package.json and package-lock.json disagree")
            for name in required:
                if f"node_modules/{name}" not in packages:
                    raise ValueError(f"{name} has no package-lock.json entry")
    except (OSError, ValueError) as error:
        return CheckResult(
            label, False, f"{error}. Restore the checked-in npm manifests."
        )
    try:
        native_compiler = typescript_native_package(app, packages)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return CheckResult(label, False, f"{error}. {repair}")
    try:
        problems = locked_package_problems(
            app, packages, native_compiler=native_compiler
        )
    except ValueError as error:
        return CheckResult(
            label, False, f"{error}. Restore the checked-in npm manifests."
        )
    if problems:
        detail = "; ".join(problems)
        return CheckResult(label, False, f"{detail}. {repair}")
    return CheckResult(label, True, str(app / "node_modules"))


def read_package_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return data


def typescript_native_package(app: Path, packages: dict[str, Any]) -> str | None:
    typescript = "node_modules/typescript"
    compiler = packages.get(typescript)
    if not isinstance(compiler, dict):
        return None
    optional = compiler.get("optionalDependencies", {})
    prefix = "@typescript/typescript-"
    if not isinstance(optional, dict) or not any(
        name.startswith(prefix) for name in optional
    ):
        return None
    node = shutil.which("node")
    if not node:
        raise ValueError("Install Node.js and ensure it is on PATH")
    # Match the Node executable npm will use, including emulated and 32-bit installs.
    host = subprocess.run(
        [node, "-p", "process.platform + '-' + process.arch"],
        cwd=app,
        capture_output=True,
        text=True,
        check=True,
        timeout=CHECK_TIMEOUT_SECONDS,
    ).stdout.strip()
    name = f"{prefix}{host}"
    if name not in optional:
        raise ValueError(f"No native TypeScript compiler is available for {host}")
    nested = f"{typescript}/node_modules/{name}"
    location = nested if nested in packages else f"node_modules/{name}"
    if location not in packages:
        raise ValueError(f"{name} has no package-lock.json entry")
    return location


def locked_package_problems(
    app: Path, packages: dict[str, Any], *, native_compiler: str | None
) -> list[str]:
    problems = []
    for location, entry in packages.items():
        if not location:
            continue
        parts = location.split("/")
        if (
            parts[0] != "node_modules"
            or any(
                part in {"", ".", ".."} or "\\" in part or ":" in part for part in parts
            )
            or not isinstance(entry, dict)
            or not isinstance(entry.get("version"), str)
        ):
            raise ValueError(f"Invalid lockfile package entry: {location}")
        version = entry["version"]
        package = app.joinpath(*parts)
        try:
            installed = read_package_json(package / "package.json")
        except FileNotFoundError:
            # npm deliberately omits optional packages on unsupported platforms.
            if (
                location == native_compiler
                or not entry.get("optional")
                or package.exists()
            ):
                problems.append(f"missing: {location} (expected {version})")
            continue
        except (OSError, ValueError):
            problems.append(f"unreadable: {location}/package.json")
            continue
        if installed.get("version") != version:
            problems.append(
                f"outdated: {location} (installed {installed.get('version')}, expected {version})"
            )
    return problems


def check_config_directory() -> CheckResult:
    config_dir = app_support_dir()
    if config_dir.exists():
        probe = config_dir / f".write-test-{uuid.uuid4()}"
        try:
            probe.write_bytes(b"")
            probe.unlink(missing_ok=True)
            return CheckResult("Config directory", True, str(config_dir))
        except OSError as error:
            with suppress(OSError):
                probe.unlink(missing_ok=True)
            return CheckResult("Config directory", False, str(error))
    parent = nearest_existing_parent(config_dir)
    writable = os.access(parent, os.W_OK)
    return CheckResult("Config directory parent", writable, str(parent))


def nearest_existing_parent(path: Path) -> Path:
    candidate = path.parent
    while not candidate.exists():
        next_candidate = candidate.parent
        if next_candidate == candidate:
            return candidate
        candidate = next_candidate
    return candidate


def app_support_dir() -> Path:
    override = os.environ.get("WGSEXTRACT_GUI_APP_DATA_NAME", "").strip()
    name = safe_path_component(override) if override else "WGSExtract-gui-dev"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / name
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        return (
            Path(local_app_data)
            if local_app_data
            else Path.home() / "AppData" / "Local"
        ) / name
    data_home = os.environ.get("XDG_DATA_HOME")
    return (
        Path(data_home).expanduser() if data_home else Path.home() / ".local" / "share"
    ) / name


def safe_path_component(value: str) -> str:
    sanitized = "".join(
        character
        if (character.isascii() and character.isalnum()) or character in "-_."
        else "-" * (2 if ord(character) > 0xFFFF else 1)
        for character in value
    )
    trimmed = sanitized.strip(".-")
    return trimmed or "bundle"


def first_line(value: str) -> str:
    return value.splitlines()[0] if value.splitlines() else ""


def print_line(value: str, *, quiet: bool) -> None:
    if not quiet:
        print(value)


if __name__ == "__main__":
    raise SystemExit(main())
