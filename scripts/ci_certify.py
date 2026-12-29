"""Certify the pushed PR head's selected host tests and generic checks."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_certifications import (  # noqa: E402
    MACOS_PR_JOBS,
    RELEASE_MACOS,
    RELEASE_TAG_PATTERN,
    WRITERS,
    CertificationTestFailure,
    gh_api,
    macos_release_description,
    publish_certification,
)
from scripts.ci_certify_inputs import (  # noqa: E402
    require_environment,
    validate_environments,
    validate_host_prerequisites,
)
from scripts.ci_changes import (  # noqa: E402
    changed_entries,
    documentation_targets,
    ready_optional_tests,
    removed_ci_policy_tests,
    routes,
    setup_checks,
)
from scripts.ci_optional_tools import SUITES, selected_suites  # noqa: E402
from scripts.ci_select_tests import (  # noqa: E402
    ci_test_targets,
    macos_test_required,
    os_selection,
    select_tests,
)
from scripts.ci_worker_lease import leased_test_memory  # noqa: E402


def windows_architecture() -> ModuleType:
    """Load the check beside this certifier, not from the installed package.

    A trusted certifier can run from another checkout, where the package is the
    PR head's: it may be older, and must not supply its own host check.
    """
    path = (
        Path(__file__)
        .resolve()
        .parents[1]
        .joinpath("src", "wgsextract_cli", "core", "windows_arm64.py")
    )
    spec = importlib.util.spec_from_file_location("_certifier_windows_arm64", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def host_platform() -> str:
    system = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}.get(
        platform.system()
    )
    if system == "windows":
        try:
            machine = windows_architecture().native_windows_python_machine()
        except (OSError, ValueError) as error:
            raise ValueError(f"Cannot certify on this Windows host: {error}") from error
        if machine != 0x8664:
            raise ValueError("Unsupported certification host")
        return "windows-x64"

    arch = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(
        platform.machine().lower()
    )
    if not system or not arch:
        raise ValueError("Unsupported certification host")
    return f"{system}-{arch}"


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, encoding="utf-8").strip()


def validate_clean_tree() -> None:
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Refusing dirty tree. Commit or stash local changes first.")


def validate_head(pr: dict[str, Any], sha: str, repository: str) -> None:
    validate_clean_tree()
    if (pr.get("head", {}).get("repo") or {}).get("full_name") != repository:
        raise ValueError("Refusing fork PR")
    if pr.get("state") != "open" or pr["head"]["sha"] != sha:
        raise ValueError(
            "HEAD is not the pushed open PR head. Check out the pushed PR head "
            "or push the intended commit to the open PR."
        )
    if git("rev-parse", "HEAD") != sha:
        raise ValueError("Local HEAD changed during certification")
    branch = git("branch", "--show-current")
    if not branch or branch != pr["head"]["ref"]:
        raise ValueError("Checkout must be on the pushed PR branch")
    remote = git("ls-remote", "origin", f"refs/heads/{branch}")
    if not remote or remote.split()[0] != sha:
        raise ValueError(
            "Origin branch does not match HEAD. Check out the pushed PR head "
            "or push the intended commit to origin."
        )


def certification_repository() -> str:
    remote = json.loads(
        subprocess.check_output(
            ["gh", "repo", "view", "--json", "nameWithOwner,isFork"],
            text=True,
            encoding="utf-8",
        )
    )
    if remote["isFork"]:
        raise ValueError("Refusing fork repository")
    repository: str = remote["nameWithOwner"]
    return repository


def require_writer(repository: str) -> None:
    user = gh_api("user")["login"]
    if (
        gh_api(f"repos/{repository}/collaborators/{user}/permission").get("permission")
        not in WRITERS
    ):
        raise ValueError("Certification requires repository write permission")


def pr_head() -> tuple[str, dict[str, Any], str]:
    validate_clean_tree()
    repository = certification_repository()
    try:
        pr_json = subprocess.check_output(
            ["gh", "pr", "view", "--json", "number"], text=True, encoding="utf-8"
        )
    except subprocess.CalledProcessError as error:
        raise ValueError(
            "Could not find the current branch's PR. Check GitHub CLI access "
            "and switch to a pushed branch with an open PR."
        ) from error
    number = json.loads(pr_json)["number"]
    pr = gh_api(f"repos/{repository}/pulls/{number}")
    sha = git("rev-parse", "HEAD")
    validate_head(pr, sha, repository)
    require_writer(repository)
    return repository, pr, sha


def pytest_basetemp(directory: Path, sha: str, name: str, index: int) -> Path:
    """Where a layer's pytest run keeps its temporary files.

    samtools, bcftools and other native Windows tools fail on paths over 260
    characters, which a worktree's out/certify/<sha>/<layer> folder plus
    pytest's per-test folders exceed, so on Windows tests run under the
    system temporary folder, as on CI's runners.
    """
    if sys.platform == "win32":
        root = Path(tempfile.gettempdir(), "wgse-certify", sha[:12])
        root.mkdir(parents=True, exist_ok=True)  # pytest makes only the leaf.
        return Path(tempfile.mkdtemp(prefix=f"{name}-{index}-", dir=root))
    return directory / f"tmp-{index}"


# Environment variables that can redirect Python's imports, stdlib, startup,
# user site-packages, or bytecode cache outside the checkout under test (for
# example, PYTHONPATH=<main checkout> from a trusted certifier wrapper).
ISOLATED_PYTHON_ENV_VARS = (
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "PYTHONUSERBASE",
    "PYTHONPLATLIBDIR",
    "PYTHONPYCACHEPREFIX",
    "PYTHONSAFEPATH",
    "VIRTUAL_ENV",
)

NO_SKIPS_SUITES = (
    "tests/test_ci_bugfix_go.py",
    "tests/test_ci_bugfix_red_green.py",
    "tests/test_imputation.py",
    "tests/test_ont_hg002.py",
    "tests/test_vep_rs.py",
)


def layer_command_env(
    name: str,
    command: list[str],
    *,
    clean_pytest_env: bool = False,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the child environment for a certification layer command.

    The trusted certifier keeps its own imports, while PR test commands and
    every subprocess they spawn see only the checkout under test.
    """
    env = dict(os.environ if base_env is None else base_env)
    for key in list(env):
        normalized = key.upper() if sys.platform == "win32" else key
        if normalized in ISOLATED_PYTHON_ENV_VARS or (
            clean_pytest_env
            and normalized.startswith("PYTEST_")
            and normalized != "PYTEST_XDIST_AUTO_NUM_WORKERS"
        ):
            del env[key]
    if name in {"macos-arm64", "linux-arm64"} and "tests/test_imputation.py" in command:
        # Imputation must use the verified package, not a GLIMPSE2
        # already on the certifier's PATH (possibly under Rosetta).
        prefix = Path(".pixi/envs/imputation/bin").resolve()
        env["PATH"] = f"{prefix}{os.pathsep}{env.get('PATH', '')}"
    return env


@dataclass(frozen=True)
class LayerResult:
    summary: str
    log: str
    pytest_count: int
    duration_s: int


def format_layer_summary(host: str, count: int, duration: int, digest: str) -> str:
    # GitHub status descriptions are limited to 140 characters.
    return f"{host[:25]} {count} pytest {duration}s sha256:{digest}"


def pytest_worker_options(
    command: list[str], workers: int | None, env: Mapping[str, str]
) -> list[str]:
    """Keep pytest flags ahead of certification, environment and default counts."""
    options = [*shlex.split(env.get("PYTEST_ADDOPTS", "")), *command]
    count: str | None = None
    maximum: str | None = None
    for index, option in enumerate(options):
        value: str | None = None
        if option in {"-n", "--numprocesses"} and index + 1 < len(options):
            value = options[index + 1]
        elif option.startswith("--numprocesses="):
            value = option.partition("=")[2]
        elif option.startswith("-n") and not option.startswith("--"):
            value = option[2:]
        # Task defaults such as test-ci's -n logical must not erase a numeric
        # PYTEST_ADDOPTS choice. Later numeric command options still win.
        if value is not None and value not in {"auto", "logical"}:
            count = value
        if option == "--maxprocesses" and index + 1 < len(options):
            maximum = options[index + 1]
        elif option.startswith("--maxprocesses="):
            maximum = option.partition("=")[2]
    if count is None:
        # A lease's own core count is a default, not a choice: leave it to the
        # suite, which also fits it to the leased memory (#2977).
        if workers is None and leased_test_memory(env) is None:
            try:
                workers = int(env.get("PYTEST_XDIST_AUTO_NUM_WORKERS", ""))
            except ValueError:
                pass
        count = str(workers) if workers is not None else "logical"
        if workers is None and maximum is None:
            maximum = "4"
    # Repeat explicit settings after the task's own command-line defaults.
    return ["-n", count, *(["--maxprocesses", maximum] if maximum is not None else [])]


def run_layer_result(
    name: str,
    commands: list[list[str]],
    sha: str,
    workers: int | None,
    *,
    stream_output: bool = False,
    clean_pytest_env: bool = False,
) -> LayerResult:
    directory = Path("out/certify") / sha / name
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "run.log"
    started = time.monotonic()
    count = 0
    with log.open("w", encoding="utf-8") as stream:
        stream.write(f"{sha} {name} {platform.node()}\n")
        for index, command in enumerate(commands):
            xml = directory / f"tests-{index}.xml"
            optional_reports: list[Path] = []
            if command[-2:] == ["scripts/build_site.py", "--check"]:
                output = tempfile.mkdtemp(prefix="site-", dir=directory)
                command = [*command, "--output", output]
            if command[:5] == [
                "pixi",
                "run",
                "--no-install",
                "python",
                "scripts/ci_optional_tools.py",
            ]:
                reports = directory / f"optional-{index}"
                optional_reports = [
                    reports / f"{Path(test).stem}.xml"
                    for test in selected_suites(
                        command[command.index("--selection") + 1]
                    )
                ]
                for report in optional_reports:
                    report.unlink(missing_ok=True)
                command = [*command, "--output", str(reports)]
            pytest_command = (
                command[1:3] == ["-m", "pytest"]
                or command[:4]
                == [
                    "pixi",
                    "run",
                    "--no-install",
                    "pytest",
                ]
                or command[:5]
                == [
                    "pixi",
                    "run",
                    "--no-install",
                    "python",
                    "scripts/ci_run_tests.py",
                ]
            )
            no_skips = pytest_command and any(
                suite in command for suite in NO_SKIPS_SUITES
            )
            env = layer_command_env(
                name, command, clean_pytest_env=clean_pytest_env or no_skips
            )
            basetemp = None
            if pytest_command:
                basetemp = pytest_basetemp(directory, sha, name, index)
                xml.unlink(missing_ok=True)
                command = [
                    *command,
                    *pytest_worker_options(command, workers, env),
                    f"--junitxml={xml}",
                    f"--basetemp={basetemp}",
                ]
            cwd = (
                "gui"
                if command[:6]
                == [
                    "pixi",
                    "run",
                    "--no-install",
                    "python",
                    "-m",
                    "unittest",
                ]
                else None
            )
            stream.write(f"\n$ {json.dumps(command)} (cwd={cwd or '.'})\n")
            stream.flush()
            print(f"{name}: {' '.join(command[:7])}", flush=True)
            try:
                if stream_output:
                    with subprocess.Popen(
                        command,
                        cwd=cwd,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    ) as process:
                        assert process.stdout is not None
                        for line in process.stdout:
                            stream.write(line)
                            print(line, end="", flush=True)
                        if process.wait():
                            raise subprocess.CalledProcessError(
                                process.returncode, command
                            )
                else:
                    subprocess.run(
                        command,
                        cwd=cwd,
                        env=env,
                        stdout=stream,
                        stderr=subprocess.STDOUT,
                        check=True,
                    )
            except subprocess.CalledProcessError as error:
                failed_reports = [*optional_reports, *([xml] if pytest_command else [])]
                if any(
                    case.find("failure") is not None
                    for report in failed_reports
                    if report.is_file()
                    for case in ET.parse(report).iter("testcase")
                ):
                    raise CertificationTestFailure(
                        error.returncode, error.cmd
                    ) from error
                raise
            finally:
                if basetemp is not None and sys.platform == "win32":

                    def writable_retry(
                        function: Any, path: str, error: BaseException
                    ) -> None:
                        os.chmod(path, stat.S_IWRITE)
                        function(path)

                    try:
                        shutil.rmtree(basetemp, onexc=writable_retry)
                    except OSError as error:
                        stream.write(
                            f"WARNING: could not clean pytest directory {basetemp}: {error}\n"
                        )
            for report in optional_reports:
                count += sum(1 for _ in ET.parse(report).iter("testcase"))
            if no_skips:
                if not xml.is_file() or xml.stat().st_size == 0:
                    raise ValueError(
                        f"CI's no-skips suite produced no JUnit report: {xml}"
                    )
                try:
                    cases = list(ET.parse(xml).iter("testcase"))
                except ET.ParseError as error:
                    raise ValueError(
                        f"CI's no-skips suite produced invalid JUnit report: {xml}"
                    ) from error
                if not cases or any(case.find("skipped") is not None for case in cases):
                    raise ValueError(
                        f"CI's no-skips suite needs installed tools: {xml}"
                    )
                count += len(cases)
            elif xml.exists():
                cases = list(ET.parse(xml).iter("testcase"))
                count += sum(case.find("skipped") is None for case in cases)
        duration = max(0, round(time.monotonic() - started))
        stream.write(f"\nExecuted {count} pytest tests in {duration}s\n")
    digest = hashlib.sha256(log.read_bytes()).hexdigest()
    summary = format_layer_summary(platform.node(), count, duration, digest)
    return LayerResult(
        summary=summary, log=str(log), pytest_count=count, duration_s=duration
    )


def run_layer(
    name: str,
    commands: list[list[str]],
    sha: str,
    workers: int | None,
    *,
    stream_output: bool = False,
    clean_pytest_env: bool = False,
) -> tuple[str, str]:
    result = run_layer_result(
        name,
        commands,
        sha,
        workers,
        stream_output=stream_output,
        clean_pytest_env=clean_pytest_env,
    )
    return result.summary, result.log


def platform_commands(
    host: str,
    targets: list[str] | str,
    smoke: bool,
    *,
    optional_tests: tuple[str, ...] = (),
    setup_selected: bool = False,
) -> list[list[str]]:
    selection = targets if isinstance(targets, str) else json.dumps(targets)
    pixi = ["pixi", "run", "--no-install"]
    commands: list[list[str]] = []
    if host == "linux-x64" and optional_tests:
        commands.append(
            [
                *pixi,
                "python",
                "scripts/ci_optional_tools.py",
                "--selection",
                json.dumps(optional_tests),
            ]
        )
    if not targets:
        return commands
    if not smoke:
        environments = {
            "linux-x64": ["default", "dev", "vep-rs", "fastvep", "delly"],
            "macos-arm64": ["default", "dev", "vep-rs", "fastvep", "delly"],
            "macos-x64": ["default", "dev", "vep-rs", "fastvep", "delly"],
            "windows-x64": ["default", "dev", "gatk", "vep-rs", "fastvep"],
            "linux-arm64": ["default", "dev", "vep", "fastvep", "delly"],
        }[host]
        commands.append(
            [
                *pixi,
                "python",
                "-c",
                "from pathlib import Path; "
                f"names={environments!r}; "
                "missing=[n for n in names if not Path('.pixi/envs', n).is_dir()]; "
                "assert not missing, f'Required CI environments missing: {missing}'",
            ]
        )
        if "vep-rs" in environments:
            commands.append(
                [
                    *pixi,
                    "python",
                    "-c",
                    "from wgsextract_cli.core.dependencies import get_tool_path as g; "
                    "assert g('vep-rs') and g('vep-cache-builder'), "
                    "'Required CI VEP-rs tools missing'",
                ]
            )
        if host in {"linux-x64", "macos-x64", "macos-arm64"}:
            commands.append(
                [*pixi, "python", "scripts/ci_certify_inputs.py", "--reference"]
            )
        if host.startswith("windows"):
            commands.append(
                [
                    "cmd",
                    "/c",
                    # .\ so cmd finds it with NoDefaultCurrentDirectoryInExePath set.
                    r".\install_windows.bat",
                    "--dry-run",
                    "--msys2-root",
                    r"C:\msys64",
                    "--skip-pacman-setup",
                ]
            )
        else:
            commands.append(["bash", "scripts/test_install_sh.sh"])
        if host in {"linux-x64", "macos-arm64", "macos-x64"}:
            commands.append([*pixi, "bash", "scripts/verify_tools.sh"])
        else:
            commands.append([*pixi, "wgsextract", "tools", "check"])
        if host == "linux-arm64":
            commands.extend(
                [
                    [*pixi, "wgsextract", "lineage", "y", "--help"],
                    ["pixi", "run", "-e", "vep", "--no-install", "vep", "--help"],
                ]
            )
    commands.append(
        [
            *pixi,
            "python",
            "scripts/ci_run_tests.py",
            "--selection",
            selection,
            "--",
            "--ci-tier",
            "all",
            "--ci-shard",
            "all",
        ]
    )
    if smoke:
        return commands
    all_tests = targets == "all"
    if all_tests or any("test_e2e_" in target for target in targets):
        commands.append(
            [
                *pixi,
                "pytest",
                "--fake-data",
                "tests/test_e2e_fast_chrM.py",
                "tests/test_e2e_full_genome.py",
            ]
        )
    if host != "windows-x64" and (all_tests or "tests/test_imputation.py" in targets):
        commands.append([*pixi, "pytest", "tests/test_imputation.py", "-rs"])
    if host == "linux-x64":
        ont = ("test_ont_hg002.py", "test_phasing.py", "test_somalier_relate.py")
        if all_tests or any(f"tests/{test}" in targets for test in ont):
            commands.append(
                [
                    *pixi,
                    "pytest",
                    *(f"tests/{test}" for test in ont),
                    "-k",
                    "not clair3",
                    "-rs",
                ]
            )
    if host == "linux-x64" and (
        setup_selected or all_tests or "tests/test_cli_parser.py" in targets
    ):
        commands.append(
            [
                *pixi,
                "python",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests/wgsextract",
            ]
        )
    if host == "windows-x64":
        for test in ("tests/test_imputation.py", "tests/test_vep_rs.py"):
            if all_tests or test in targets:
                commands.append(
                    [
                        *pixi,
                        "pytest",
                        test,
                        "-p",
                        "no:randomly",
                        "-rs",
                        "-o",
                        "addopts=",
                    ]
                )
    return commands


def generic_steps(head: HeadSelection) -> list[tuple[str, list[str]]]:
    """Name each generic check, so a caller can run or report them separately.

    A ``-tools`` step only checks that the step after it can run on this host.
    """
    paths, repository = head.paths, head.repository
    pixi = ["pixi", "run", "--no-install"]
    steps = [
        ("ruff", [*pixi, "ruff", "check", "."]),
        ("typecheck", [*pixi, "typecheck"]),
        ("actionlint", [*pixi, "actionlint"]),
        ("actions", [*pixi, "python", "scripts/validate_github_actions.py"]),
        ("site-sources", [*pixi, "python", "scripts/validate_site_sources.py"]),
    ]
    policy = ci_test_targets(
        paths, repository=repository, removed_ci_tests=head.removed_ci_tests
    )
    if policy:
        node_policy = [
            target for target in policy if target == "tests/test_ci_bugfix_red_green.py"
        ]
        other_policy = [
            target for target in policy if target != "tests/test_ci_bugfix_red_green.py"
        ]
        if other_policy:
            steps.append(("policy", [*pixi, "pytest", *other_policy]))
        if node_policy:
            steps.append(
                (
                    "replay-tools",
                    [
                        *pixi,
                        "python",
                        "-c",
                        "import json, shutil, subprocess; "
                        "from pathlib import Path; "
                        "node = shutil.which('node'); "
                        "assert node and int(subprocess.check_output([node, '--version'], text=True).split('.')[0][1:]) >= 22, "
                        "'Node 22+ is required to certify tests/test_ci_bugfix_red_green.py'; "
                        "assert shutil.which('npm'), 'npm is required to certify tests/test_ci_bugfix_red_green.py'; "
                        "entry = Path('gui/next/node_modules/typescript/lib/typescript.js'); "
                        "assert entry.is_file(), "
                        "'Missing gui/next/node_modules/typescript; run npm ci --ignore-scripts in gui/next or let hosted CI cover this SHA'; "
                        "lock_path = Path('gui/next/package-lock.json'); "
                        "lock = json.loads(lock_path.read_text(encoding='utf-8')).get('packages', {}).get('node_modules/typescript', {}) "
                        "if lock_path.is_file() else {}; "
                        "installed_path = Path('gui/next/node_modules/.package-lock.json'); "
                        "installed = json.loads(installed_path.read_text(encoding='utf-8')).get('packages', {}).get('node_modules/typescript', {}) "
                        "if installed_path.is_file() else {}; "
                        "assert not lock or ("
                        "installed.get('version') == lock.get('version') "
                        "and installed.get('integrity') == lock.get('integrity')"
                        "), "
                        "'Stale gui/next/node_modules/typescript; run npm ci --ignore-scripts in gui/next or let hosted CI cover this SHA'",
                    ],
                )
            )
            steps.append(("replay-tests", [*pixi, "pytest", *node_policy]))
    python_files = [
        path for path in paths if path.endswith(".py") and (repository / path).is_file()
    ]
    cli_files = [path for path in python_files if not path.startswith("gui/")]
    gui_files = [path for path in python_files if path.startswith("gui/")]
    if cli_files:
        steps.extend(
            [
                (
                    "python-lint",
                    [*pixi, "ruff", "check", "--no-force-exclude", "--", *cli_files],
                ),
                (
                    "python-format",
                    [
                        *pixi,
                        "ruff",
                        "format",
                        "--check",
                        "--no-force-exclude",
                        "--",
                        *cli_files,
                    ],
                ),
            ]
        )
    if gui_files:
        steps.extend(
            [
                (
                    "gui-python-compile",
                    [*pixi, "python", "-m", "compileall", "-q", *gui_files],
                ),
                (
                    "gui-python-lint",
                    [
                        *pixi,
                        "ruff",
                        "check",
                        "--isolated",
                        "--target-version",
                        "py313",
                        "--select",
                        "E9,F63,F7,F82",
                        "--",
                        *gui_files,
                    ],
                ),
            ]
        )
    docs = documentation_targets(paths, head.affected, repository=repository)
    if docs:
        steps.append(("docs", [*pixi, "pytest", *docs]))
    site_routed = routes(
        paths, repository=repository, removed_ci_tests=head.removed_ci_tests
    )["site"]
    if site_routed:
        steps += [
            (
                "site-tools",
                [
                    *pixi,
                    "python",
                    "-c",
                    "from scripts.ci_certify_inputs import validate_site_dependencies; validate_site_dependencies()",
                ],
            ),
            (
                "site",
                [*pixi, "-e", "dev", "python", "scripts/build_site.py", "--check"],
            ),
            (
                "mockups",
                [
                    *pixi,
                    "python",
                    "-c",
                    "from pathlib import Path; assert Path('gui/mockups').is_dir()",
                ],
            ),
        ]
    return steps


def generic_commands(head: HeadSelection) -> list[list[str]]:
    return [command for _, command in generic_steps(head)]


@dataclass(frozen=True)
class HeadSelection:
    """What one PR head certifies, read only from the checkout under test.

    A trusted certifier may run its own main-checkout scripts inside the PR
    worktree. Main can hold tests the head lacks (#2417), so the import graph
    and test files come from the head's tree, and the paths from its diff
    against the merge base.
    """

    repository: Path
    paths: list[str]
    removed_ci_tests: frozenset[str]
    affected: list[str] | str
    optional_tests: tuple[str, ...]
    cli: bool
    platform_targets: list[str] | str


def head_selection(base: str, sha: str, host: str) -> HeadSelection:
    repository = Path(git("rev-parse", "--show-toplevel"))
    entries = changed_entries(base, sha)
    paths = [path for _, path in entries]
    removed_ci_tests = removed_ci_policy_tests(base, sha, entries)
    affected = select_tests(
        paths, repository=repository, removed_ci_tests=removed_ci_tests
    )
    cli = routes(paths, repository=repository, removed_ci_tests=removed_ci_tests)["cli"]
    lane = {
        "linux-x64": "ubuntu",
        "linux-arm64": "arm64",
        "macos-arm64": "macos",
        "macos-x64": "macos",
        "windows-x64": "windows",
    }[host]
    from scripts.ci_macos_routes import macos_diff_relevant

    platform_targets = os_selection(
        paths,
        affected,
        cli=cli,
        repository=repository,
        macos_required=macos_test_required(
            paths,
            affected,
            repository=repository,
            diff_relevant=macos_diff_relevant(base, sha, repository=repository),
        ),
    )[lane]
    return HeadSelection(
        repository=repository,
        paths=paths,
        removed_ci_tests=removed_ci_tests,
        affected=affected,
        optional_tests=tuple(
            ready_optional_tests(
                paths,
                affected,
                repository=repository,
                removed_ci_tests=removed_ci_tests,
            )
        ),
        cli=cli,
        platform_targets=platform_targets,
    )


BASE_ENVIRONMENTS = ("default", "dev")


def required_environments(
    name: str,
    host: str,
    cli: bool,
    targets: list[str] | str,
    *,
    optional_tests: tuple[str, ...] = (),
) -> list[str]:
    environments = list(BASE_ENVIRONMENTS)
    if name == "linux-x64" and host == "linux-x64":
        environments += sorted({SUITES[test][0].lower() for test in optional_tests})
    if name == "generic" or not cli or not targets:
        return environments
    environments += ["vep" if host == "linux-arm64" else "vep-rs", "fastvep"]
    if host in {"linux-x64", "linux-arm64", "macos-arm64", "macos-x64"}:
        environments.append("delly")
    if host == "windows-x64":
        environments.append("gatk")
    if targets == "all" or "tests/test_imputation.py" in targets:
        environments.append("imputation")
    if host == "linux-x64" and (
        targets == "all"
        or any(
            path in targets
            for path in (
                "tests/test_ont_hg002.py",
                "tests/test_phasing.py",
                "tests/test_somalier_relate.py",
            )
        )
    ):
        environments += ["pacbio", "phasing", "somalier"]
    return environments


def validate_release_tag(repository: str, tag: str, sha: str) -> None:
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Refusing dirty tree")
    ref = gh_api(f"repos/{repository}/git/ref/tags/{tag}")["object"]
    if ref["type"] == "tag":
        ref = gh_api(f"repos/{repository}/git/tags/{ref['sha']}")["object"]
    if ref["type"] != "commit" or ref["sha"] != sha or git("rev-parse", "HEAD") != sha:
        raise ValueError(f"Checkout must match the pushed release tag {tag}")


def run_release_suite(
    sha: str, workers: int | None, *, stream_output: bool = False
) -> tuple[str, str]:
    validate_host_prerequisites()
    validate_environments(
        required_environments(RELEASE_MACOS, RELEASE_MACOS, True, "all")
    )
    pixi = ["pixi", "run", "--no-install"]
    commands = [
        *platform_commands(RELEASE_MACOS, "all", False),
        [*pixi, "package-smoke"],
        [
            *pixi,
            "wgsextract",
            "dev",
            "benchmark",
            "--dataset",
            "real",
            "--profile",
            "smoke",
        ],
        [
            *pixi,
            "pytest",
            "tests/test_smoke_real_full.py",
            "--ci-require-real-data",
        ],
    ]
    return run_layer(
        RELEASE_MACOS,
        commands,
        sha,
        workers,
        clean_pytest_env=True,
        stream_output=stream_output,
    )


def certify_release_tag(
    tag: str,
    workers: int | None,
    *,
    remote: str | None = None,
    remote_config: Path = Path("config.toml"),
) -> None:
    from scripts.ci_certify_hosts import hosts_for
    from scripts.ci_certify_macos import certify_macos_build_gates
    from scripts.ci_certify_remote import (
        REPOSITORY,
        remote_certification_host,
        remote_release_layer,
    )

    if not re.fullmatch(RELEASE_TAG_PATTERN, tag):
        raise ValueError("Expected a release tag vX.Y.Z")
    if not remote and host_platform() != RELEASE_MACOS:
        raise ValueError("Release tag certification requires native macOS ARM64")
    repository = certification_repository()
    sha = git("rev-parse", "HEAD")
    validate_release_tag(repository, tag, sha)
    require_writer(repository)

    def verify_tag() -> None:
        validate_release_tag(repository, tag, sha)

    def certify_suite(operation: Callable[[], tuple[str, str]]) -> None:
        def attestation() -> tuple[str, str]:
            summary, log = operation()
            verify_tag()
            return macos_release_description(tag, summary), log

        summary, log = publish_certification(
            repository, sha, RELEASE_MACOS, attestation
        )
        print(f"{RELEASE_MACOS}: {summary} (log {log})")

    if remote:
        if repository != REPOSITORY:
            raise ValueError("Unsupported remote certification repository")
        hosts = [
            host
            for host in hosts_for(remote, remote_config)
            if host.platform == RELEASE_MACOS
        ]
        if not hosts:
            raise ValueError("Release tag certification requires native macOS ARM64")
        with remote_certification_host(hosts) as host:
            builds_ok = certify_macos_build_gates(
                repository, sha, workers, verify_tag, host=host
            )
            certify_suite(
                lambda: remote_release_layer(sha, RELEASE_MACOS, workers, host)
            )
    else:
        builds_ok = certify_macos_build_gates(repository, sha, workers, verify_tag)
        certify_suite(lambda: run_release_suite(sha, workers))
    if not builds_ok:
        raise ValueError(
            "One or more macOS build gates were not certified; hosted CI covers them"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--platform-only", action="store_true")
    mode.add_argument("--generic-only", action="store_true")
    parser.add_argument(
        "--builds",
        choices=MACOS_PR_JOBS,
        nargs="+",
        help="Certify these macOS PR jobs; add --platform-only for the native test lane.",
    )
    mode.add_argument(
        "--release-tag",
        metavar="vX.Y.Z",
        help="Certify this release tag on native macOS ARM64.",
    )
    parser.add_argument("--remote", metavar="ALIAS_OR_PLATFORM")
    parser.add_argument("--remote-config", type=Path, default=Path("config.toml"))
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Check local PR prerequisites without running tests or posting statuses.",
    )
    parser.add_argument(
        "--prepared-only",
        action="store_true",
        help="For a remote run, refuse missing prepared inputs instead of provisioning.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        choices=range(1, 5),
        default=None,
        help="Force this worker count; default: memory-aware, up to four on the execution host.",
    )
    args = parser.parse_args()
    if args.builds and (
        not args.remote or args.prepared_only or args.generic_only or args.release_tag
    ):
        parser.error("--builds requires --remote and a fresh build")
    if args.preflight and (args.remote or args.release_tag):
        parser.error("--preflight is for local PR certification only")
    if args.release_tag:
        if args.prepared_only:
            parser.error("--release-tag always requires prepared CLI environments")
        certify_release_tag(
            args.release_tag,
            args.workers,
            remote=args.remote,
            remote_config=args.remote_config,
        )
        return
    repository, pr, sha = pr_head()
    if args.remote:
        from scripts.ci_certify_remote import certify_remote

        certify_remote(repository, pr, sha, args)
        return
    host = host_platform()
    if host == RELEASE_MACOS and not args.generic_only:
        hint = "Use --remote macos-arm64 --platform-only for native Mac checks."
        if args.platform_only:
            parser.error(hint)
        print(f"Running generic checks only. {hint}", file=sys.stderr)
        args.generic_only = True
    for environment in BASE_ENVIRONMENTS:
        require_environment(environment)
    base: str = pr["base"]["sha"]
    preflight_result = f"Preflight passed for PR #{pr['number']} at {sha}"
    if args.preflight:
        if subprocess.run(
            ["git", "cat-file", "-e", f"{base}^{{commit}}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode:
            raise ValueError(
                f"Missing PR base commit: {base}; run git fetch origin {base}"
            )
        if args.generic_only:
            print(preflight_result)
            return
    else:
        subprocess.run(["git", "fetch", "origin", base], check=True)
    head = head_selection(base, sha, host)
    environments = {"generic": list(BASE_ENVIRONMENTS)}
    if not args.generic_only:
        environments[host] = required_environments(
            host,
            host,
            head.cli,
            head.platform_targets,
            optional_tests=head.optional_tests,
        )
        for environment in environments[host]:
            if environment not in BASE_ENVIRONMENTS:
                require_environment(environment)
    if args.preflight:
        print(preflight_result)
        return

    layers = {}
    if not args.generic_only:
        layers[host] = platform_commands(
            host,
            head.platform_targets,
            not head.cli,
            optional_tests=head.optional_tests,
            setup_selected=setup_checks(head.paths),
        )
    if not args.platform_only:
        layers["generic"] = generic_commands(head)
    summaries = []
    for name, commands in layers.items():

        def operation(
            name: str = name,
            commands: list[list[str]] = commands,
        ) -> tuple[str, str]:
            if name != "generic" and (
                head.platform_targets or (host == "linux-x64" and head.optional_tests)
            ):
                validate_host_prerequisites(
                    reference=head.cli
                    and bool(head.platform_targets)
                    and host in {"linux-x64", "macos-arm64", "macos-x64"}
                )
            validate_environments(environments[name])
            summary, log = run_layer(
                name, commands, sha, args.workers, clean_pytest_env=True
            )
            validate_head(
                gh_api(f"repos/{repository}/pulls/{pr['number']}"), sha, repository
            )
            return summary, log

        summary, log = publish_certification(repository, sha, name, operation)
        summaries.append(f"{name}: {summary} (log `{log}`)")
    subprocess.run(
        [
            "gh",
            "pr",
            "comment",
            str(pr["number"]),
            "--body",
            f"(AI): self-certified `{sha}` — " + "; ".join(summaries),
        ],
        check=True,
    )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Certification refused/failed: {error}") from error
