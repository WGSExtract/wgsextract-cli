"""Shared constants for static fail-open test selection."""

from __future__ import annotations

from typing import Any

SITE_SOURCE_TEST = "tests/test_ci_site_sources.py"
NATIVE_UPSTREAM_TEST = "tests/test_ci_native_upstream.py"
CI_TEST_HELPERS = frozenset(
    {
        "tests/ci_certify_helpers.py",
        "tests/ci_routing_helpers.py",
        "tests/ci_selection_helpers.py",
        "tests/pytester_helpers.py",
    }
)
SMOKE_TESTS = ("tests/test_microarray_vendor_formats.py", "tests/test_table_writer.py")
REMOTE_CERTIFICATION_TEST = "tests/test_ci_certify_remote.py"
REMOTE_CERTIFICATION_INPUTS = {
    REMOTE_CERTIFICATION_TEST,
    "scripts/ci_certify.py",
    "scripts/ci_certify_hosts.py",
    "scripts/ci_certify_remote.py",
    "scripts/ci_certify_remote_worker.py",
    "scripts/ci_certify_ssh.py",
}
OS_WORKFLOWS = {
    "ubuntu": ".github/workflows/ubuntu_ci.yml",
    "macos": ".github/workflows/macos_ci.yml",
    "windows": ".github/workflows/windows_ci.yml",
    "arm64": ".github/workflows/linux_arm64.yml",
}

# Build policy names from the package prefix so the selector's own literal
# scan doesn't mistake these comparisons for application dependencies.
APP_PACKAGE = "wgsextract_cli"
APP_PREFIX = APP_PACKAGE + "."
CLI_MAIN = APP_PREFIX + "main"
CLI_DUNDER_MAIN = APP_PREFIX + "__main__"
CLI_PARSER = APP_PREFIX + "cli.parser"
CLI_HELP = APP_PREFIX + "cli.help"
LAZY_LOADER = APP_PREFIX + "cli._lazy"
COMMAND_REGISTRY = APP_PREFIX + "commands.registry"
REGISTRATION_PREFIX = APP_PREFIX + "cli.registration."
HELP_INDEX = APP_PREFIX + "cli.help_index"
CHILD_COMMAND = APP_PREFIX + "core.child_command"
CLI_HELPERS = "tests.cli_helpers"
IN_PROCESS_CLI = "tests.fakes.in_process_cli"
VCF_CLI_HELPERS = "tests._vcf_cli_helpers"
VCF_PIPELINE_HELPERS = "tests.vcf_pipeline_helpers"
VEP_PGS_HELPERS = "tests.vep_pgs_helpers"
CLI_BOUNDARY = frozenset(
    {
        COMMAND_REGISTRY,
        CLI_PARSER,
        CLI_MAIN,
        CLI_DUNDER_MAIN,
        CLI_HELP,
        HELP_INDEX,
        CHILD_COMMAND,
        CLI_HELPERS,
        IN_PROCESS_CLI,
        VCF_CLI_HELPERS,
    }
)
_CLI_ALWAYS_ALL_BOUNDARY = frozenset(
    {COMMAND_REGISTRY, CLI_HELP, HELP_INDEX, CLI_DUNDER_MAIN}
)
_SAFE_PARSER_NON_BUILDER_EXPORTS = frozenset(
    {
        "DEFAULT_CONFIG",
        "GLOBAL_OPTIONS_TITLE",
        "add_shared_arguments",
        "bootstrap_default_config",
        "config_path_from_argv",
        "run_config",
    }
)
_GLOBAL_VALUE_FLAGS = frozenset(
    {
        "--input",
        "-i",
        "--outdir",
        "-o",
        "--genome",
        "--ref",
        "--threads",
        "-t",
        "--memory",
        "-m",
        "--tmp-dir",
        "--working-copies",
        "--working-copy-dir",
        "--working-copy-max-size",
        "--working-copy-idle-hours",
        "--log-file",
        "--config",
        "--network",
        "--allow-online-only",
        "--result-file",
        "--parent-run",
        "--root-run",
        "--run-step",
        "--read-scope",
        "--parent-pid",
    }
)
_GLOBAL_BOOL_FLAGS = frozenset(
    {
        "--json",
        "--card",
        "--no-card",
        "--quiet",
        "--debug",
        "--keep-awake",
        "--no-keep-awake",
        "--atomic-output",
        "--no-atomic-output",
        "--allow-large-download",
    }
)
PACKAGE_SMOKE_FILES = frozenset(
    {
        "pyproject.toml",
        "scripts/build_package_artifacts.py",
        "scripts/gen_server_openapi.py",
        "scripts/package_smoke.py",
    }
)
PACKAGE_SMOKE_ROOT_MODULES = (
    "scripts.build_package_artifacts",
    "scripts.gen_server_openapi",
    HELP_INDEX,
    CLI_MAIN,
)
PACKAGE_SMOKE_PREFIXES = ("src/wgsextract_cli/", "scripts/")

FileScan = dict[str, Any]
