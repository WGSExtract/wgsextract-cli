"""Guard the lazy API-to-runner boundary and independent parameter specs."""

import ast
import functools
import inspect
import pickle
import subprocess
import sys
from collections.abc import Iterable, Iterator
from importlib.util import resolve_name
from pathlib import Path

from wgsextract_cli import api

SOURCE = Path(__file__).resolve().parents[1] / "src"
PACKAGE = SOURCE / "wgsextract_cli"
API = PACKAGE / "api"
API_PACKAGE = "wgsextract_cli.api"
COMMANDS = "wgsextract_cli.commands"
FACADES = {
    f"wgsextract_cli.api.{path.stem}" for path in (API / "_specs").glob("[a-z]*.py")
} | {"wgsextract_cli.api.vcf"}
EXPORTS = {f"{API_PACKAGE}._public", f"{API_PACKAGE}._exports"}


@functools.cache
def _parsed_imports(
    path: Path,
) -> tuple[tuple[tuple[int, str, bool], ...], tuple[tuple[int, str, bool], ...]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = ".".join(path.parent.relative_to(SOURCE).parts)
    eager: list[tuple[int, str, bool]] = []
    all_imports: list[tuple[int, str, bool]] = []
    pending: list[tuple[ast.AST, bool]] = [(tree, False)]
    while pending:
        node, in_function = pending.pop()
        node_type = type(node)
        if node_type is ast.FunctionDef or node_type is ast.AsyncFunctionDef:
            for child in ast.iter_child_nodes(node):
                pending.append((child, True))
            continue
        if node_type is ast.Import:
            for alias in node.names:
                entry = (node.lineno, alias.name, alias.name == API_PACKAGE)
                all_imports.append(entry)
                if not in_function:
                    eager.append(entry)
        elif node_type is ast.ImportFrom:
            module = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                target = f"{module}.{alias.name}"
                flat_api = target == API_PACKAGE or (
                    module == API_PACKAGE
                    and (not alias.name.startswith("_") or alias.name == "__all__")
                )
                entry = (node.lineno, target, flat_api)
                all_imports.append(entry)
                if not in_function:
                    eager.append(entry)
        else:
            for child in ast.iter_child_nodes(node):
                pending.append((child, in_function))
    return tuple(eager), tuple(all_imports)


def _imports(path: Path, *, eager_only: bool) -> Iterator[tuple[int, str, bool]]:
    eager, all_imports = _parsed_imports(path)
    return iter(eager if eager_only else all_imports)


def _forbidden(
    paths: Iterable[Path],
    targets: set[str],
    *,
    eager_only: bool = False,
    forbid_flat_api: bool = False,
) -> list[str]:
    prefixes = tuple(f"{target}." for target in targets)
    return sorted(
        f"{path.relative_to(PACKAGE)}:{line}: {module}"
        for path in paths
        for line, module, flat_api in _imports(path, eager_only=eager_only)
        if module in targets
        or module.startswith(prefixes)
        or (forbid_flat_api and flat_api)
    )


def test_1718_api_dispatch_imports_command_runners_lazily() -> None:
    violations = _forbidden(API.rglob("*.py"), {COMMANDS}, eager_only=True)
    assert not violations, "\n".join(violations)


def test_1785_parameter_specs_do_not_import_runners_or_dispatch() -> None:
    specs = [
        *(API / "_specs").glob("*.py"),
        *(API / "vcf_specs").glob("*.py"),
        *API.glob("_ref_*.py"),
    ]
    violations = _forbidden(
        specs,
        {COMMANDS, "wgsextract_cli.cli"} | FACADES | EXPORTS,
        forbid_flat_api=True,
    )
    assert not violations, "\n".join(violations)


def test_1785_runners_and_registration_use_specs_not_dispatch() -> None:
    runners = list((PACKAGE / "commands").rglob("*.py"))
    registration = list((PACKAGE / "cli/registration").rglob("*.py"))
    support = "wgsextract_cli.api.support"
    violations = _forbidden(registration, FACADES | EXPORTS, forbid_flat_api=True)
    violations += _forbidden(
        runners, FACADES - {support} | EXPORTS, forbid_flat_api=True
    )
    # report-issue invokes support's public report builders, not a command dispatcher.
    violations += _forbidden(runners, {support}, eager_only=True)
    assert not violations, "\n".join(violations)


def test_1785_runner_and_parser_imports_do_not_load_dispatch_facades() -> None:
    """#1785/#1788: parsing must not eagerly import facades or command helpers."""
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"""
import sys
import wgsextract_cli.commands.reads.align
import wgsextract_cli.commands.reads.files
import wgsextract_cli.commands.call.bcftools
import wgsextract_cli.commands.annotate.custom
import wgsextract_cli.commands.vcf.inputs
from wgsextract_cli.cli.help import command_index
from wgsextract_cli.cli.parser import build_parser

facades = {sorted(FACADES)!r}
assert not (loaded := set(facades).intersection(sys.modules)), loaded
command_index(build_parser()[0])
assert not (loaded := set(facades).intersection(sys.modules)), loaded
for package in ("wgsextract_cli.commands._lineage", "wgsextract_cli.commands.microarray"):
    assert not (loaded := [
        name for name in sys.modules if name == package or name.startswith(package + ".")
    ]), loaded
""",
        ],
        cwd=SOURCE.parent,
        check=True,
    )


def test_2836_microarray_and_lookup_leaf_imports_stay_independent() -> None:
    """Packages, independent tasks and legacy Unit must not load heavy runners."""
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import importlib
import pickle
import sys

def check(module, *, package=False):
    for forbidden in (
        "wgsextract_cli.commands.microarray.make",
        "wgsextract_cli.commands.lookup.variant",
    ):
        assert forbidden not in sys.modules, (module.__name__, forbidden)
    if package:
        assert "pyliftover" not in sys.modules, module.__name__

check(importlib.import_module("wgsextract_cli.commands.microarray"), package=True)
check(importlib.import_module("wgsextract_cli.commands.lookup"), package=True)
check(importlib.import_module("wgsextract_cli.commands._microarray.reuse"))
check(importlib.import_module("wgsextract_cli.commands.microarray.compare"))
check(importlib.import_module("wgsextract_cli.commands.microarray.identify"))
check(importlib.import_module("wgsextract_cli.commands.microarray.reuse"))
check(importlib.import_module("wgsextract_cli.commands.microarray.vcf"))
check(importlib.import_module("wgsextract_cli.commands.lookup.gene"))

from wgsextract_cli.commands.microarray.reuse import Unit

assert pickle.loads(b"cwgsextract_cli.commands._microarray.reuse\\nUnit\\n.") is Unit
""",
        ],
        cwd=SOURCE.parent,
        check=True,
    )


def test_1785_legacy_param_pickle_path_and_source_discovery() -> None:
    legacy = pickle.loads(b"cwgsextract_cli.api.reads\nReadsAlignParams\n.")
    assert legacy is api.ReadsAlignParams
    assert "class ReadsAlignParams(" in inspect.getsource(legacy)
    params = api.ReadsAlignParams(r1="sample.fastq")
    assert pickle.loads(pickle.dumps(params)) == params


def test_1786_core_does_not_import_execution_layers() -> None:
    upper = ("api", "cli", "commands", "main", "__main__", "server")
    violations = _forbidden(
        (PACKAGE / "core").rglob("*.py"), {f"wgsextract_cli.{layer}" for layer in upper}
    )
    assert not violations, "\n".join(violations)


def test_2650_api_does_not_import_cli() -> None:
    violations = _forbidden(API.rglob("*.py"), {"wgsextract_cli.cli"})
    assert not violations, "\n".join(violations)


def test_2606_certification_catalog_does_not_import_registry_or_cli() -> None:
    violations = _forbidden(
        [PACKAGE / "commands" / "_certification.py"],
        {"wgsextract_cli.commands.registry", "wgsextract_cli.cli"},
    )
    assert not violations, "\n".join(violations)


def test_2606_platform_support_and_online_only_do_not_couple_into_hubs() -> None:
    violations = _forbidden([API / "_platform_support.py"], {COMMANDS})
    violations += _forbidden(
        [
            API / "_online_only.py",
            PACKAGE / "server" / "online_only_inputs.py",
            PACKAGE / "server" / "online_only_approval.py",
            PACKAGE / "server" / "catalog_sizes.py",
        ],
        {"wgsextract_cli.server.operations", "wgsextract_cli.server.job_paths"},
    )
    assert not violations, "\n".join(violations)


def test_2606_commands_do_not_reexport_cli_registration() -> None:
    command_files = [
        path
        for path in (PACKAGE / "commands").rglob("*.py")
        if path != PACKAGE / "commands" / "registry.py"
    ]
    violations = _forbidden(command_files, {"wgsextract_cli.cli.registration"})
    assert not violations, "\n".join(violations)


def test_2606_htslib_helpers_stays_decoupled_from_cli_and_dispatch() -> None:
    htslib_helpers = Path(__file__).resolve().parent / "htslib_helpers.py"
    tree = ast.parse(
        htslib_helpers.read_text(encoding="utf-8"), filename=str(htslib_helpers)
    )
    forbidden = (
        "wgsextract_cli.cli",
        "wgsextract_cli.main",
        "wgsextract_cli.commands",
        "wgsextract_cli.api",
        "wgsextract_cli.server",
    )
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in forbidden or alias.name.startswith(
                    tuple(f"{p}." for p in forbidden)
                ):
                    found.append(f"htslib_helpers.py:{node.lineno}: {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            for target in (
                node.module,
                *(f"{node.module}.{alias.name}" for alias in node.names),
            ):
                if target in forbidden or target.startswith(
                    tuple(f"{p}." for p in forbidden)
                ):
                    found.append(f"htslib_helpers.py:{node.lineno}: {target}")
    assert not found, "\n".join(found)


def test_2606_command_needs_registry_metadata_and_cli_style_stay_decoupled() -> None:
    violations = _forbidden(
        [
            PACKAGE / "commands" / "_command_needs.py",
            PACKAGE / "commands" / "_registry_metadata.py",
        ],
        {"wgsextract_cli.commands.registry", "wgsextract_cli.cli"},
    )
    violations += _forbidden(
        [API / "_cli_args.py", API / "_command_kinds.py"],
        {"wgsextract_cli.api._runtime", COMMANDS},
    )
    violations += _forbidden(
        [
            PACKAGE / "cli" / "_style.py",
            PACKAGE / "cli" / "hints.py",
            PACKAGE / "cli" / "help_topics.py",
            PACKAGE / "cli" / "dispatch.py",
        ],
        {
            "wgsextract_cli.cli.help",
            "wgsextract_cli.cli.parser",
            "wgsextract_cli.commands.registry",
        },
    )
    violations += _forbidden(
        [API / "support.py"],
        {"wgsextract_cli.commands.registry"},
    )
    assert not violations, "\n".join(violations)


def test_2606_server_specs_and_helpers_stay_decoupled_from_operations_hub() -> None:
    server = PACKAGE / "server"
    non_worker_server = [
        path
        for path in server.glob("*.py")
        if path.name not in {"operations.py", "worker.py"}
    ]
    violations = _forbidden(
        [*non_worker_server, PACKAGE / "commands" / "serve.py"],
        {"wgsextract_cli.server.operations"},
    )
    violations += _forbidden(
        [
            server / "path_guard.py",
            server / "operation_specs.py",
            server / "disk_volumes.py",
        ],
        FACADES | EXPORTS | {"wgsextract_cli.api._runtime"},
        forbid_flat_api=True,
    )
    violations += _forbidden(
        [
            server / "online_only_inputs.py",
            server / "analysis_downloads.py",
            server / "reference_resources.py",
            server / "library_fingerprint.py",
            server / "reference_probe.py",
        ],
        {COMMANDS},
    )
    violations += _forbidden(
        [server / "reference_checksum_paths.py"],
        {
            "wgsextract_cli.commands.workflow._workflows",
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "wgsextract_cli.commands.health",
            "wgsextract_cli.commands.ref.library_commands",
            "wgsextract_cli.commands.data_resources.datasets",
            "wgsextract_cli.commands.ref.genomes",
            "wgsextract_cli.commands.ref.status",
            "wgsextract_cli.commands.ref.library_status",
            "wgsextract_cli.commands.ref.status_runner",
            "wgsextract_cli.commands.data_resources.status",
            "wgsextract_cli.commands.vcf.resource_ref_check",
            "wgsextract_cli.commands.annotate.resource_ref_check",
            "wgsextract_cli.commands.vcf.annotation_helpers",
            "wgsextract_cli.commands.annotate.annotation_helpers",
            "wgsextract_cli.commands.vcf.matching",
            "wgsextract_cli.commands.annotate.matching",
            "wgsextract_cli.commands.vcf.matching_tables",
            "wgsextract_cli.commands.annotate.matching_tables",
            "wgsextract_cli.commands.vcf.info",
            "wgsextract_cli.commands.inspect.vcf",
            "wgsextract_cli.commands.vcf.qc_tools",
            "wgsextract_cli.commands.qc.vcf_tools",
            "wgsextract_cli.commands.vcf.resource_cache",
            "wgsextract_cli.commands.annotate.resource_cache",
            "wgsextract_cli.commands.qc.fake_data_cmd",
            "wgsextract_cli.commands.qc.fake_data",
            "wgsextract_cli.commands.qc.bam_writer",
            "wgsextract_cli.commands.dev.fake_data_cmd",
            "wgsextract_cli.commands.dev.fake_data",
            "wgsextract_cli.commands.dev.bam_writer",
        },
    )
    assert not violations, "\n".join(violations)


def test_2606_operation_specs_match_operations_catalog() -> None:
    import typing
    from types import ModuleType

    from wgsextract_cli.api import _server_reads
    from wgsextract_cli.api._params import Params
    from wgsextract_cli.core.results import CommandResult
    from wgsextract_cli.server.operation_specs import (
        find_spec,
        get_operation_spec,
        spec_operations,
    )
    from wgsextract_cli.server.operations import operations
    from wgsextract_cli.server.path_guard import QUERIES

    public_groups = [
        value
        for name in api.__all__
        if isinstance(value := getattr(api, name), ModuleType)
    ]
    expected: dict[str, tuple[type[Params], object, str]] = {}
    for module in (*public_groups, _server_reads):
        for fn_name, function in vars(module).items():
            if (
                fn_name.startswith("_")
                or not inspect.isfunction(function)
                or function.__module__ != module.__name__
            ):
                continue
            hints = typing.get_type_hints(function)
            cls = hints.get("params")
            if not (
                isinstance(cls, type)
                and issubclass(cls, Params)
                and hints.get("return") is CommandResult
                and not cls.LOCAL_ONLY
            ):
                continue
            op_name = cls.COMMAND.replace(" ", "/")
            kind = "query" if cls.COMMAND in QUERIES else "job"
            expected[op_name] = (cls, function, kind)

    specs = spec_operations()
    ops = operations()
    assert list(ops.keys()) == list(expected.keys())
    assert list(specs.keys()) == list(expected.keys())
    for name, (cls, function, kind) in expected.items():
        op = ops[name]
        assert op.name == name
        assert op.params is cls
        assert op.run is function
        assert op.kind == kind
        spec = specs[name]
        assert spec.name == name
        assert spec.params is cls
        assert spec.kind == kind
        assert find_spec(name).params is cls
        found = get_operation_spec(name)
        assert found is not None and found.params is cls


def test_2606_importing_main_does_not_load_commands_or_registration() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
import wgsextract_cli.main

forbidden = ("wgsextract_cli.cli.registration", "wgsextract_cli.commands")
loaded = [
    name
    for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
]
assert not loaded, loaded
""",
        ],
        cwd=SOURCE.parent,
        check=True,
    )


def test_2606_vcf_specs_shared_preserves_public_module_name() -> None:
    from wgsextract_cli.api.vcf_specs.shared import reference_evidence_param

    assert reference_evidence_param.__module__ == "wgsextract_cli.api.vcf"


def test_2606_phase6_help_catalog_and_core_leaf_boundaries() -> None:
    core = PACKAGE / "core"
    help_catalog = PACKAGE / "commands" / "_help_catalog"
    help_groups = {
        f"wgsextract_cli.commands._help_catalog.{path.stem}"
        for path in help_catalog.glob("[a-z]*.py")
    }
    violations = _forbidden(
        [help_catalog / "__init__.py"],
        help_groups,
    )
    violations += _forbidden(
        [core / "working_copy_options.py"],
        {"wgsextract_cli.core.working_copies", "wgsextract_cli.core.config"},
    )
    violations += _forbidden(
        [core / "config.py"],
        {"wgsextract_cli.core.working_copies"},
    )
    violations += _forbidden(
        [
            core / "ref_library" / "assets.py",
            core / "ref_library" / "mitochondrial.py",
        ],
        {"wgsextract_cli.core.variant_files"},
    )
    violations += _forbidden(
        [core / "vcf_reference.py"],
        {"wgsextract_cli.core.dbsnp", "wgsextract_cli.core.annotation_resources"},
    )
    violations += _forbidden(
        [
            core / "dbsnp_paths.py",
            core / "_gtex_track.py",
            core / "_regulatory_track.py",
            core / "_resource_mirror_catalog.py",
        ],
        {
            "wgsextract_cli.core.ref_library.downloads",
            "wgsextract_cli.core.ref_library.download_resume",
            "wgsextract_cli.core.ref_library.resolver",
            "wgsextract_cli.core.resource_mirrors",
        },
    )
    violations += _forbidden(
        [core / "ref_library" / "resolver.py"],
        {"wgsextract_cli.core.gtex_data", "wgsextract_cli.core.regulatory_data"},
    )
    violations += _forbidden(
        [core / "resource_releases.py"],
        {"wgsextract_cli.core.resource_mirrors"},
    )
    violations += _forbidden(
        [API / "_platform_support.py"],
        {"wgsextract_cli.core.imputation_panel"},
    )
    assert not violations, "\n".join(violations)

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from wgsextract_cli.commands._help_catalog import CommandHelp, _h

assert CommandHelp and _h
loaded = [
    name
    for name in sys.modules
    if name.startswith("wgsextract_cli.commands._help_catalog.")
]
assert not loaded, loaded
""",
        ],
        cwd=SOURCE.parent,
        check=True,
    )

    spawn_hooks = Path(__file__).resolve().parent / "fakes" / "spawn_hooks.py"
    tree = ast.parse(spawn_hooks.read_text(encoding="utf-8"), filename=str(spawn_hooks))
    forbidden_hooks = (
        "tests.fakes.in_process_cli",
        "wgsextract_cli.main",
        "wgsextract_cli.cli",
    )
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in forbidden_hooks or alias.name.startswith(
                    tuple(f"{p}." for p in forbidden_hooks)
                ):
                    found.append(f"spawn_hooks.py:{node.lineno}: {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            for target in (
                node.module,
                *(f"{node.module}.{alias.name}" for alias in node.names),
            ):
                if target in forbidden_hooks or target.startswith(
                    tuple(f"{p}." for p in forbidden_hooks)
                ):
                    found.append(f"spawn_hooks.py:{node.lineno}: {target}")
    assert not found, "\n".join(found)


def test_2836_reference_dataset_runners_preserve_runtime_annotations() -> None:
    from typing import get_type_hints

    from wgsextract_cli.api._specs.data import (
        DataCheckParams,
        DataGetParams,
        DataRemoveParams,
    )
    from wgsextract_cli.commands.data_resources import (
        acmg_data,
        cytobands,
        gtex,
        regulatory,
    )

    for runner in (acmg_data.run_acmg_data, regulatory.run_regulatory):
        assert get_type_hints(runner)["params"] is DataGetParams
    for runner in (acmg_data.check_acmg_data, regulatory.check_regulatory):
        assert get_type_hints(runner)["params"] is DataCheckParams
    for runner in (acmg_data.remove_acmg_data, regulatory.remove_regulatory):
        assert get_type_hints(runner)["params"] is DataRemoveParams
    for runner in (cytobands.run_cytobands, gtex.run_gtex):
        assert get_type_hints(runner)["params"] == (
            DataGetParams | DataCheckParams | DataRemoveParams
        )


def test_2836_developer_package_keeps_synthetic_data_lazy() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from wgsextract_cli.commands import dev, qc

for module in ("fake_data_cmd", "fake_data", "bam_writer"):
    assert "wgsextract_cli.commands.dev." + module not in sys.modules
    assert "wgsextract_cli.commands.qc." + module not in sys.modules
assert set(dev.__all__) == {
    "cmd_fake_data", "run_fake_data", "generate_fake_genomics_data"
}
for name in dev.__all__:
    assert name in dir(dev)
    assert not hasattr(qc, name)
assert dev.run_fake_data.__module__ == "wgsextract_cli.commands.dev.fake_data_cmd"
assert dev.generate_fake_genomics_data.__module__ == "wgsextract_cli.commands.dev.fake_data"
""",
        ],
        cwd=SOURCE.parent,
        check=True,
    )
