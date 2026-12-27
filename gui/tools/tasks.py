#!/usr/bin/env python3
"""Cross-platform developer tasks for WGS Extract GUI.

Usage: tools/tasks.py <action> [target] [--dry-run]

The Makefile (macOS/Linux) and make.ps1 (Windows) both delegate here, so every
host runs the same commands.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from precheck import check_npm_dependencies

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = "app"
TAURI_MANIFEST = f"{APP_DIR}/web/packagers/tauri/Cargo.toml"
IS_WINDOWS = sys.platform.startswith("win")
PYTHON = sys.executable
PYTHON_TEST_DIRS = ("tools/tests", "tools/localization/tests", "tools/packaging/tests")
# Drives the WGSExtract bundle's POSIX wrapper scripts.
POSIX_TEST_DIRS = ("tests/wgsextract",)

Command = list[str]


def bundle_root() -> str:
    return str(Path(os.environ.get("BUNDLE") or "examples/WGSExtract").resolve())


def web_port() -> str:
    return os.environ.get("PORT") or "8787"


def npm(*args: str) -> Command:
    return ["npm", "--prefix", APP_DIR, *args]


def npm_next(*args: str) -> Command:
    return ["npm", "--prefix", "next", *args]


def python(*args: str) -> Command:
    return [PYTHON, *args]


def setup(_: str) -> list[Command]:
    return (
        [powershell("scripts/dev_setup.ps1")]
        if IS_WINDOWS
        else [["sh", "scripts/dev_setup.sh"]]
    )


def precheck(_: str) -> list[Command]:
    return [python("tools/precheck.py")]


def bundle_paths() -> list[str]:
    bundles = sorted(
        path
        for path in (REPO_ROOT / "examples").iterdir()
        if (path / "manifest.json").is_file()
    )
    bundles += sorted(
        path.parent
        for path in (REPO_ROOT / "tests" / "conformance").glob("*/manifest.json")
    )
    return [path.relative_to(REPO_ROOT).as_posix() for path in bundles]


def lint(_: str) -> list[Command]:
    return [
        npm("run", "check"),
        npm_next("run", "format:check"),
        npm_next("run", "lint"),
        npm_next("run", "typecheck"),
        [
            "node",
            f"{APP_DIR}/scripts/run-daemon.mjs",
            "validate-bundle",
            "--quiet",
            *bundle_paths(),
        ],
        python("tools/localization/lint_locales.py", "--strict"),
        python("tools/localization/lint_next_locales.py"),
        python("scripts/gen_classic_labels.py", "--check"),
        python("-m", "ruff", "check", "tools", "scripts", "tests"),
        [
            "npx",
            "--prefix",
            APP_DIR,
            "jscpd",
            "--config",
            ".jscpd.json",
            "--reporters",
            "console",
            ".",
        ],
    ]


def lint_cached(_: str) -> list[Command]:
    """Local hooks reuse typed-lint results; CI still uses the uncached action."""
    return [
        npm_next("run", "lint:cached")
        if command == npm_next("run", "lint")
        else command
        for command in lint("")
    ]


# These change what the checks do, so every file needs checking again.
COMPLETE_LINT_INPUTS = {
    ".jscpd.json",
    "tsconfig.base.json",
    "app/package.json",
    "app/package-lock.json",
    "app/tsconfig.json",
    "next/.prettierignore",
    "next/.prettierrc.json",
    "next/eslint.config.js",
    "next/package.json",
    "next/package-lock.json",
    "next/scripts/eslint-localization.mjs",
    "next/scripts/lint-cached.mjs",
    "next/svelte.config.js",
    "next/tests/tsconfig.json",
    "next/tsconfig.json",
    "tools/precheck.py",
    "tools/tasks.py",
}
ESLINT_SUFFIXES = (".js", ".cjs", ".mjs", ".ts", ".svelte")
TYPED_SUFFIXES = (".ts", ".mts", ".svelte", ".json")
# npm runs through cmd.exe on Windows, which caps a command line at 8191 characters.
MAX_CHANGED_PATH_CHARS = 4000


def is_prose(path: str) -> bool:
    """No lint command reads these files."""
    return path.startswith(("docs/", "devdocs/", "mockups/")) or (
        "/" not in path and path.endswith(".md")
    )


def lint_changed(files: list[str]) -> list[Command]:
    """Commit-hook lint: slow checks cover only what the changed files can affect.

    `files` are repository-relative, as pre-commit passes them. Checks that are
    not narrowed here always run; `lint` and CI remain the complete check.
    """
    paths = [file.replace("\\", "/").removeprefix("gui/") for file in files]
    paths = [path for path in paths if not is_prose(path)]
    if not paths:
        return []
    next_files = [
        path.removeprefix("next/") for path in paths if path.startswith("next/")
    ]
    if (
        COMPLETE_LINT_INPUTS.intersection(paths)
        or len(" ".join(next_files)) > MAX_CHANGED_PATH_CHARS
    ):
        return lint_cached("")

    def touches(*prefixes: str) -> bool:
        return any(path.startswith(prefixes) for path in paths)

    eslint_files = [path for path in next_files if path.endswith(ESLINT_SUFFIXES)]
    # Next UI imports Classic's shared types and some of its client modules.
    typecheck = touches("app/shared/", "app/web/src/") or any(
        path.endswith(TYPED_SUFFIXES) for path in next_files
    )
    # The app build also generates the types that Next UI lint and typecheck read.
    build = (
        typecheck
        or bool(eslint_files)
        or touches("app/scripts/", "app/web/", "resources/")
    )
    bundles = touches("app/scripts/", "examples/", "resources/", "tests/conformance/")

    commands: list[Command] = []
    for command in lint(""):
        if command == npm("run", "check"):
            selected = build
        elif command == npm_next("run", "format:check"):
            selected = bool(next_files)
            command = npm_next("run", "format:changed", "--", *next_files)
        elif command == npm_next("run", "lint"):
            selected = bool(eslint_files)
            command = npm_next("run", "lint:changed", "--", *eslint_files)
        elif command == npm_next("run", "typecheck"):
            selected = typecheck
        elif "validate-bundle" in command:
            selected = bundles
        else:
            selected = True
        if selected:
            commands.append(command)
    return commands


def test(_: str) -> list[Command]:
    test_dirs = (
        PYTHON_TEST_DIRS if IS_WINDOWS else (*PYTHON_TEST_DIRS, *POSIX_TEST_DIRS)
    )
    return [
        npm_next("test"),
        npm("test"),
        *(python("-m", "unittest", "discover", "-s", path) for path in test_dirs),
    ]


def tauri_check(_: str) -> list[Command]:
    manifest = ["--locked", "--manifest-path", TAURI_MANIFEST]
    return [
        ["cargo", "test", *manifest],
        ["cargo", "clippy", *manifest, "--all-targets", "--", "-D", "warnings"],
    ]


def build(target: str) -> list[Command]:
    return {
        "web": [npm("run", "build")],
        "tauri": [npm("run", "tauri:build")],
    }[target]


def run(target: str) -> list[Command]:
    if target == "browser":
        [command] = run("dev")
        return [[*command, "--open"]]
    return {
        "web": [
            npm("run", "start", "--", "--bundle", bundle_root(), "--port", web_port())
        ],
        "dev": [
            npm("run", "dev", "--", "--bundle", bundle_root(), "--port", web_port())
        ],
        "tauri": [npm("run", "tauri:dev")],
    }[target]


def package(target: str) -> list[Command]:
    if target == "tauri" and IS_WINDOWS:
        return [powershell("tools/packaging/windows/package_tauri.ps1")]
    if IS_WINDOWS:
        raise SystemExit(f"package {target} runs on macOS or Linux hosts")
    return [python("tools/packaging/posix/package_release.py", target)]


def powershell(script: str) -> Command:
    executable = shutil.which("pwsh") or shutil.which("powershell.exe") or "powershell"
    return [executable, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script]


def clean(_: str) -> list[Command]:
    paths = [
        f"{APP_DIR}/dist",
        "next/dist",
        f"{APP_DIR}/.cache",
        f"{APP_DIR}/web/packagers/tauri/target",
        "out",
    ]
    return [python("-c", CLEAN_SCRIPT, *paths)]


CLEAN_SCRIPT = (
    "import shutil, sys\n"
    "for path in sys.argv[1:]:\n"
    "    shutil.rmtree(path, ignore_errors=True)\n"
    "    print(f'removed {path}')\n"
)


def ci(_: str) -> list[Command]:
    return [*lint(""), *test(""), *tauri_check("")]


# action -> (handler, default target, allowed targets)
ACTIONS: dict[str, tuple[Callable[[str], list[Command]], str, tuple[str, ...]]] = {
    "setup": (setup, "", ()),
    "precheck": (precheck, "", ()),
    "lint": (lint, "", ()),
    "lint-cached": (lint_cached, "", ()),
    "test": (test, "", ()),
    "tauri-check": (tauri_check, "", ()),
    "ci": (ci, "", ()),
    "build": (build, "web", ("web", "tauri")),
    "run": (run, "web", ("web", "dev", "browser", "tauri")),
    "package": (package, "tauri", ("tauri", "tauri-windows-cross")),
    "clean": (clean, "", ()),
}


def resolve(action: str, target: str | None) -> list[Command]:
    if action not in ACTIONS:
        raise SystemExit(
            f"unknown action: {action}\nKnown actions: {', '.join(ACTIONS)}"
        )
    handler, default_target, targets = ACTIONS[action]
    chosen = target or default_target
    if targets and chosen not in targets:
        raise SystemExit(
            f"unknown {action} target: {chosen}\nKnown targets: {', '.join(targets)}"
        )
    if not targets and target:
        raise SystemExit(f"{action} does not take a target")
    return handler(chosen)


def execute(command: Command) -> int:
    if command[0] == "npm":
        dependencies = check_npm_dependencies(REPO_ROOT, command[2])
        if not dependencies.passed:
            print(f"FAIL {dependencies.label} - {dependencies.detail}", file=sys.stderr)
            return 1
    executable = shutil.which(command[0]) or command[0]
    env = None
    if command[0] == "cargo":
        # Native unit tests don't need the release bundle or its generated assets.
        env = {
            **os.environ,
            "TAURI_CONFIG": '{"build":{"frontendDist":null},"bundle":{"resources":[],"externalBin":[]}}',
        }
    return subprocess.run(
        [executable, *command[1:]], cwd=REPO_ROOT, check=False, env=env
    ).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("action", choices=list(ACTIONS))
    parser.add_argument("target", nargs="?")
    parser.add_argument(
        "--ui",
        choices=("classic", "next"),
        help="Choose the UI for run dev or run browser.",
    )
    parser.add_argument(
        "--test-concurrency",
        type=int,
        help="Explicit Node unit-test worker count for test or ci (default: memory-aware).",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        help="For lint-cached: check only these changed files (repository-relative).",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print commands without running them."
    )
    args = parser.parse_args(argv)
    if args.ui and (args.action != "run" or args.target not in {"dev", "browser"}):
        parser.error("--ui requires run dev or run browser")

    if args.test_concurrency is not None and (
        args.action not in {"test", "ci"} or args.test_concurrency < 1
    ):
        parser.error("--test-concurrency needs a positive count and test or ci")
    if args.files is not None and args.action != "lint-cached":
        parser.error("--files requires lint-cached")
    commands = resolve(args.action, args.target)
    if args.files is not None:
        commands = lint_changed(args.files)
    if args.test_concurrency is not None:
        commands = [
            [*command, "--", f"--test-concurrency={args.test_concurrency}"]
            if command[:3]
            in (["npm", "--prefix", "next"], ["npm", "--prefix", APP_DIR])
            and command[3:] == ["test"]
            else command
            for command in commands
        ]
    if args.ui == "next":
        commands = [
            npm_next(
                "run",
                "dev",
                "--",
                "--port",
                web_port(),
                *(["--open"] if args.target == "browser" else []),
            )
        ]
    elif args.ui == "classic":
        commands = [[*command, "--ui", "classic"] for command in commands]
    for command in commands:
        print(f"+ {shlex.join(command)}", flush=True)
        if args.dry_run:
            continue
        status = execute(command)
        if status != 0:
            return status
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
