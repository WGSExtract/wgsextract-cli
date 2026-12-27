"""Run one reviewed PR workflow's Apple silicon steps in a disposable clone."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml

from scripts.ci_certifications import ARTIFACT_BUILDS, MACOS_PR_JOBS, RELEASE_MACOS
from scripts.ci_certify import git, host_platform, layer_command_env
from scripts.ci_certify_inputs import digest


def expand(value: str) -> str:
    value = value.replace("${{ matrix.platform }}", "osx-arm64").replace(
        "${{ matrix.workers }}", "2"
    )
    if "${{" in value:
        raise ValueError(f"Unrecognised workflow expression in {value}")
    return value


def setup_commands(action: str, options: dict[str, str | bool]) -> list[str]:
    if action == "./.github/actions/rust-cache":
        return []
    if action == "actions/checkout" and options == {"persist-credentials": False}:
        return []
    if action == "./.github/actions/setup-pixi":
        if options == {"install": "false"}:
            return ["pixi --version"]
        if options == {"environments": "dev"}:
            return ["pixi install --locked -e dev"]
    if action == "actions/setup-python" and options == {"python-version": "3.13"}:
        return ["python -c 'import sys; assert sys.version_info[:2] == (3, 13)'"]
    if action == "./.github/actions/setup-gui":
        if options == {
            "npm-install": "none",
            "rust": "true",
            "tauri-linux-libraries": "true",
        }:
            return [
                "rustup toolchain install stable --profile minimal",
                "rustc --version",
            ]
        go = """test "$(go env GOVERSION | cut -d. -f1,2)" = "go$(awk '/^go / {print $2}' daemon/go.mod | cut -d. -f1,2)" """
        if options == {"npm-install": "none", "go": "true"}:
            return [go]
        if options == {"npm-install": "ci-ignore-scripts", "cli-python": "true"}:
            return [
                go,
                """test "$(node -p 'process.versions.node.split(".")[0]')" = 24""",
                "cd gui/app && npm ci --ignore-scripts",
                "cd gui/next && npm ci --ignore-scripts",
                "python -c 'import sys; assert sys.version_info[:2] == (3, 13)'",
                "python -m venv .venv && .venv/bin/python -m pip install --quiet --editable .",
            ]
    raise ValueError(f"Unsupported macOS setup: {action} {options}")


def run_step(
    commands: list[str],
    cwd: Path,
    env: dict[str, str],
    extra: dict[str, str],
    timeout: int,
) -> None:
    # Actions gives each step fresh command files. The only output consumer in
    # these jobs is the hosted Rust cache, which local builds never write.
    with tempfile.TemporaryDirectory(dir=cwd) as work:
        files = {f"GITHUB_{key}": Path(work, key) for key in ("PATH", "ENV", "OUTPUT")}
        for path in files.values():
            path.touch()
        step_env = env | extra | {key: str(path) for key, path in files.items()}
        for command in commands:
            print("+", command, flush=True)
            subprocess.run(
                ["bash", "-eo", "pipefail", "-c", command],
                cwd=cwd,
                env=step_env,
                check=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
            )
        for line in files["GITHUB_ENV"].read_text(encoding="utf-8").splitlines():
            if not line:
                continue
            key, sep, value = line.partition("=")
            if (
                not sep
                or not key.isidentifier()
                or key.startswith(("GITHUB_", "RUNNER_"))
            ):
                raise ValueError("Unsupported GITHUB_ENV entry")
            env[key] = value
        for line in files["GITHUB_PATH"].read_text(encoding="utf-8").splitlines():
            if line:
                env["PATH"] = line + os.pathsep + env["PATH"]


def rustup_proxies(rustup: Path) -> Path:
    # Rustup installs its proxies as hard links or symlinks to itself. Homebrew
    # keeps them in its keg, behind shell wrappers and the separate rust formula.
    keg = rustup.resolve().parent.parent / "libexec/bin"
    for directory in (rustup.parent, keg):
        installed = directory / "rustup"
        if all(
            (proxy := directory / name).is_file()
            and installed.is_file()
            and proxy.samefile(installed)
            for name in ("cargo", "rustc")
        ):
            return directory
    raise ValueError(
        f"Tauri requires rustup proxies; expected cargo and rustc in {rustup.parent}"
    )


def prepare_gui_tools(workflow: str, root: Path, env: dict[str, str]) -> None:
    path = env["PATH"]
    if workflow == "gui-rust":
        cargo = Path(env.get("CARGO_HOME", Path.home() / ".cargo")) / "bin"
        rustup = shutil.which("rustup", path=f"{cargo}{os.pathsep}{path}")
        if not rustup:
            raise ValueError("Tauri requires rustup with the cargo and rustc proxies")
        rustup_dir = rustup_proxies(Path(rustup))
        env.update(
            PATH=f"{rustup_dir}{os.pathsep}{path}",
            RUSTUP_TOOLCHAIN="stable",
            CARGO_BUILD_JOBS=env.get("COMPUTE_LEASE_CORES", "2"),
        )
    elif workflow == "gui-ci":
        # Pixi can put a newer Node ahead of the worker's hosted-version tools.
        for directory in path.split(os.pathsep):
            node = shutil.which("node", path=directory)
            if node and shutil.which("npm", path=directory):
                version = subprocess.check_output(
                    [node, "--version"], env=env, text=True, timeout=10
                )
                if version.startswith("v24."):
                    env["PATH"] = f"{directory}{os.pathsep}{path}"
                    return
        raise ValueError(
            "GUI tests require Node 24 and npm together on the worker PATH"
        )
    elif workflow == "gui-dev-setup":
        # The workflow keeps only go's directory on a fresh user's PATH.
        # Homebrew and Pixi also put Node, Cargo or uv there.
        isolated = root.parent / "setup-go"
        isolated.mkdir()
        for name in ("CARGO_HOME", "RUSTUP_HOME"):
            env.pop(name, None)
        for name in ("go", "gofmt"):
            tool = shutil.which(name, path=path)
            if not tool:
                raise ValueError(f"GUI setup requires {name} on the worker PATH")
            (isolated / name).symlink_to(Path(tool).resolve())
        env.update(PATH=f"{isolated}{os.pathsep}{path}", SHELL="/bin/zsh")


def run_steps(root: Path, workflow: str) -> str:
    source = root / ".github/workflows" / f"{workflow}.yml"
    spec = yaml.safe_load(source.read_text(encoding="utf-8"))
    job = spec["jobs"][MACOS_PR_JOBS[workflow]]
    directory = spec.get("defaults", {}).get("run", {}).get("working-directory", ".")
    env = layer_command_env(RELEASE_MACOS, [], clean_pytest_env=True)
    for key in list(env):
        if key.startswith(("PIXI_PROJECT_", "GH_", "GITHUB_")):
            del env[key]
    env.update(CI="true", GITHUB_WORKSPACE=str(root), GITHUB_EVENT_NAME="pull_request")
    if workflow == "dev_setup":
        home = root.parent / "home"
        home.mkdir()
        env.update(
            HOME=str(home), PATH="/usr/bin:/bin:/usr/sbin:/sbin", SHELL="/bin/zsh"
        )
        env.pop("PIXI_HOME", None)
    artifacts: dict[str, str] = {}
    ran = False
    for step in job["steps"]:
        condition = step.get("if")
        if condition in {"runner.os == 'Windows'", "runner.os == 'Linux'"}:
            continue
        if condition not in {None, "runner.os != 'Windows'", "always()"}:
            raise ValueError(f"Unsupported condition: {condition}")
        action = step.get("uses", "").partition("@")[0]
        options = step.get("with", {})
        if action == "actions/upload-artifact":
            for path in sorted(root.glob(expand(options["path"]))):
                artifacts[path.relative_to(root).as_posix()] = digest(path)
            continue
        if action:
            if action == "./.github/actions/setup-gui":
                prepare_gui_tools(workflow, root, env)
            commands = setup_commands(action, options)
            cwd = root
        else:
            commands = [expand(step["run"])]
            cwd = root / step.get("working-directory", directory)
            ran = True
        extra = {k: expand(v) for k, v in step.get("env", {}).items()}
        run_step(
            commands,
            cwd,
            env,
            extra,
            60 * step.get("timeout-minutes", job["timeout-minutes"]),
        )
        if action == "./.github/actions/setup-gui" and workflow == "gui-ci":
            env["PATH"] = f"{root}/.venv/bin:{env['PATH']}"
    if not ran or bool(artifacts) != (workflow in ARTIFACT_BUILDS):
        raise ValueError("Missing build commands or unexpected artifact set")
    manifest = "".join(f"{value}  {name}\n" for name, value in artifacts.items())
    print(manifest, end="", flush=True)
    if len(artifacts) > 1:
        return hashlib.sha256(manifest.encode()).hexdigest()
    return next(iter(artifacts.values()), "-")


def run_build(sha: str, workflow: str) -> str:
    if host_platform() != RELEASE_MACOS or git("rev-parse", "HEAD") != sha:
        raise ValueError("Expected native macOS ARM64 at the exact head")
    output = Path("out/certify", sha, workflow).resolve()
    output.mkdir(parents=True, exist_ok=True)
    # No ignored outputs from an earlier layer; dev setup may install Git hooks.
    with tempfile.TemporaryDirectory(dir=output) as work:
        root = Path(work) / "repo"
        # As actions/checkout: one commit and no tags. A release tag from the
        # worker's repository makes the app build and test as a release.
        git("init", "--quiet", str(root))
        git(
            *("-C", str(root), "fetch", "--quiet", "--depth=1", "--no-tags"),
            *(git("rev-parse", "--show-toplevel"), sha),
        )
        git("-C", str(root), "checkout", "--quiet", "--detach", sha)
        evidence = run_steps(root, workflow)
        if git("-C", str(root), "rev-parse", "HEAD") != sha:
            raise ValueError("Build checkout changed")
        return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", required=True, choices=MACOS_PR_JOBS)
    args = parser.parse_args()
    print("Artifact SHA-256:", run_build(git("rev-parse", "HEAD"), args.dry_run))
