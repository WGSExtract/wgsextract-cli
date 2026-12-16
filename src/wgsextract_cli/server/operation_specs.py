"""Spec-only server operation discovery (schemas, params, deletion checks).

Loads only ``api._specs.*``, ``api.vcf_specs.*`` and ``api._ref_*`` parameter
modules — never API runner facades or ``commands.*`` implementations — so
OpenAPI generation, preflight, job planning and path checks stay decoupled from
command execution.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from importlib import import_module
from types import ModuleType
from typing import Any

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs._server_bam import REMOVE
from wgsextract_cli.core.results import CommandResult

from .path_guard import QUERIES, REFERENCE_REMOVAL, Operation, params_from_json
from .request_errors import RequestError
from .transport import Kind


def _spec_only_run(*_args: Any, **_kwargs: Any) -> CommandResult:
    raise RuntimeError(
        "Spec-only Operation cannot be executed; resolve via server.operations.find()."
    )


_SPEC_GROUPS: dict[str, tuple[Callable[[], ModuleType], ...]] = {
    "analyze": (lambda: import_module("wgsextract_cli.api._specs.analyze"),),
    "ancestry": (lambda: import_module("wgsextract_cli.api._specs.ancestry"),),
    "annotate": (
        lambda: import_module("wgsextract_cli.api.vcf_specs.files"),
        lambda: import_module("wgsextract_cli.api.vcf_specs.annotations"),
        lambda: import_module("wgsextract_cli.api._specs.vep"),
    ),
    "bam": (
        lambda: import_module("wgsextract_cli.api._specs.bam"),
        lambda: import_module("wgsextract_cli.api._specs._server_bam"),
    ),
    "call": (
        lambda: import_module("wgsextract_cli.api._specs.extract"),
        lambda: import_module("wgsextract_cli.api.vcf_specs.calling"),
        lambda: import_module("wgsextract_cli.api.vcf_specs.files"),
    ),
    "consensus": (
        lambda: import_module("wgsextract_cli.api._specs.extract"),
        lambda: import_module("wgsextract_cli.api.vcf_specs.files"),
        lambda: import_module("wgsextract_cli.api._specs.raw"),
    ),
    "dev": (lambda: import_module("wgsextract_cli.api._specs.dev"),),
    "example-genome": (lambda: import_module("wgsextract_cli.api._specs.examples"),),
    "extract": (lambda: import_module("wgsextract_cli.api._specs.extract"),),
    "fastq": (lambda: import_module("wgsextract_cli.api._specs.fastq"),),
    "health": (
        lambda: import_module("wgsextract_cli.api._specs.health.clinical"),
        lambda: import_module("wgsextract_cli.api._specs.health._typing_specs"),
        lambda: import_module("wgsextract_cli.api._specs.health.panel"),
    ),
    "info": (lambda: import_module("wgsextract_cli.api._specs.info"),),
    "lineage": (lambda: import_module("wgsextract_cli.api._specs.lineage"),),
    "lookup": (lambda: import_module("wgsextract_cli.api._specs.lookup"),),
    "methylation": (lambda: import_module("wgsextract_cli.api._specs.methylation"),),
    "microarray": (lambda: import_module("wgsextract_cli.api._specs.microarray"),),
    "mygenomes": (lambda: import_module("wgsextract_cli.api._specs.mygenomes"),),
    "pet-align": (lambda: import_module("wgsextract_cli.api._specs.pet"),),
    "qc": (lambda: import_module("wgsextract_cli.api._specs.qc"),),
    "raw": (lambda: import_module("wgsextract_cli.api._specs.raw"),),
    "reads": (
        lambda: import_module("wgsextract_cli.api._specs.reads.align"),
        lambda: import_module("wgsextract_cli.api._specs.reads.files"),
        lambda: import_module("wgsextract_cli.api._specs.extract"),
    ),
    "ref": (
        lambda: import_module("wgsextract_cli.api._specs.ref"),
        lambda: import_module("wgsextract_cli.api._ref_resources"),
        lambda: import_module("wgsextract_cli.api._ref_ybrowse"),
        lambda: import_module("wgsextract_cli.api._ref_genomes"),
        lambda: import_module("wgsextract_cli.api._ref_recheck"),
        lambda: import_module("wgsextract_cli.api._ref_acmg"),
    ),
    "report": (lambda: import_module("wgsextract_cli.api._specs.report"),),
    "sample": (lambda: import_module("wgsextract_cli.api._specs.sample"),),
    "sign": (lambda: import_module("wgsextract_cli.api._specs.sign"),),
    "tools": (lambda: import_module("wgsextract_cli.api._specs.tools"),),
    "vcf": (
        lambda: import_module("wgsextract_cli.api.vcf_specs.files"),
        lambda: import_module("wgsextract_cli.api.vcf_specs.compare"),
    ),
    "vep": (lambda: import_module("wgsextract_cli.api._specs.vep"),),
}
_SPEC_GROUP_ALIASES = {"report-delta": "report"}

# Canonical catalog order, kept in lockstep with server.operations.operations()
# (verified by tests/test_import_layers.py).
_OPERATION_ORDER: tuple[str, ...] = (
    "analyze/comprehensive",
    "analyze/batch-gen",
    "ancestry/admixture",
    "ancestry/relate",
    "ancestry/roh",
    "annotate/custom",
    "annotate/clinvar",
    "annotate/revel",
    "annotate/gnomad",
    "annotate/gnomad-sv",
    "annotate/pharmgkb",
    "annotate/regulatory",
    "annotate/gtex",
    "annotate/vep",
    "annotate/phylop",
    "annotate/cadd",
    "annotate/gerp",
    "annotate/spliceai",
    "annotate/alphamissense",
    "annotate/chain",
    "bam/to-cram",
    "bam/to-bam",
    "bam/unalign",
    "bam/identify",
    "bam/to-ubam",
    "call/mt",
    "call/y",
    "call/all",
    "call/small",
    "call/cnv",
    "call/sv",
    "call/phase",
    "call/impute",
    "consensus/mt",
    "consensus/apply",
    "consensus/dfasta",
    "consensus/to-gvcf",
    "dev/fake-data",
    "example-genome/list",
    "example-genome/download",
    "extract/region",
    "extract/hirisplex-s",
    "fastq/info",
    "fastq/merge",
    "health/acmg",
    "health/pgx",
    "health/callability",
    "health/cyp2d6",
    "health/smn",
    "health/target-cnv",
    "health/paralogs",
    "health/hla",
    "health/repeats",
    "health/pgs",
    "health/panel/bed",
    "health/panel/check",
    "health/panel/audit",
    "info",
    "info/gene",
    "info/calculate-coverage",
    "info/coverage-sample",
    "info/chip",
    "lineage/mt",
    "lineage/y",
    "lineage/y-str",
    "lineage/y-private",
    "lookup",
    "methylation/pileup",
    "methylation/regions",
    "microarray",
    "microarray/compare",
    "microarray/merge",
    "microarray/liftover",
    "mygenomes/list",
    "mygenomes/show",
    "mygenomes/scan",
    "mygenomes/add",
    "mygenomes/remove",
    "mygenomes/set",
    "pet-align",
    "qc/fastp",
    "qc/fastqc",
    "qc/multiqc",
    "qc/multiqc-metrics",
    "qc/vcf",
    "qc/contamination",
    "raw/info",
    "raw/compare",
    "raw/phase",
    "reads/align",
    "reads/realign",
    "reads/basecall",
    "reads/sort",
    "reads/unsort",
    "reads/index",
    "reads/unindex",
    "reads/merge",
    "reads/split",
    "reads/extract",
    "reads/subset",
    "reads/repair",
    "reads/archive",
    "reads/restore",
    "ref/aadr",
    "ref/somalier",
    "ref/imputation",
    "ref/ancestry",
    "ref/gnomad-sv",
    "ref/gtex",
    "ref/regulatory",
    "ref/ybrowse",
    "ref/yleaf",
    "ref/haplogrep",
    "ref/index",
    "ref/dense-sa",
    "ref/count-ns",
    "ref/verify",
    "ref/library",
    "ref/library-list",
    "ref/library-delete",
    "ref/status",
    "ref/test-genome",
    "ref/recheck",
    "ref/cytobands",
    "ref/gene-map",
    "ref/clinvar",
    "ref/dbsnp",
    "ref/revel",
    "ref/phylop",
    "ref/gnomad",
    "ref/spliceai",
    "ref/alphamissense",
    "ref/pharmgkb",
    "ref/cadd",
    "ref/gerp",
    "ref/acmg-data",
    "ref/bootstrap",
    "ref/microarray-targets",
    "report",
    "report-delta",
    "sample/show",
    "sample/set",
    "sample/unset",
    "sample/detect-sex",
    "sign/create",
    "sign/verify",
    "tools/check",
    "tools/list",
    "vcf/filter",
    "vcf/export",
    "vcf/compare",
    "vcf/repair",
    "vcf/trio",
    "vcf/info",
    "vcf/index",
    "vcf/unindex",
    "vcf/compress",
    "vcf/sort",
    "vcf/gvcf-to-vcf",
    "vcf/merge",
    "vep/download",
    "vep/verify",
    "vep/delete",
    "bam/verify-conversion",
    "bam/remove-source",
)


@functools.cache
def _module_specs(module: ModuleType) -> dict[str, Operation]:
    found: dict[str, Operation] = {}
    for obj in vars(module).values():
        if (
            isinstance(obj, type)
            and issubclass(obj, Params)
            and obj is not Params
            and bool(obj.COMMAND)
            and not obj.LOCAL_ONLY
            and obj.__module__ == module.__name__
        ):
            op_name = obj.COMMAND.replace(" ", "/")
            kind: Kind = "query" if obj.COMMAND in QUERIES else "job"
            found[op_name] = Operation(op_name, obj, _spec_only_run, kind)
    return found


@functools.cache
def spec_operations() -> dict[str, Operation]:
    """Every server operation's spec, in the canonical API order."""
    found: dict[str, Operation] = {}
    seen_loaders: set[Callable[[], ModuleType]] = set()
    for loaders in _SPEC_GROUPS.values():
        for load in loaders:
            if load in seen_loaders:
                continue
            seen_loaders.add(load)
            found.update(_module_specs(load()))
    ordered = {name: found[name] for name in _OPERATION_ORDER if name in found}
    for name, op in found.items():
        if name not in ordered:
            ordered[name] = op
    return ordered


def get_operation_spec(path: str) -> Operation | None:
    """Resolve one canonical operation spec without loading runners or the full catalog."""
    group = path.partition("/")[0]
    group = _SPEC_GROUP_ALIASES.get(group, group)
    if loaders := _SPEC_GROUPS.get(group):
        for load in loaders:
            if op := _module_specs(load()).get(path):
                return op
    return None


def find_spec(name: str) -> Operation:
    if op := get_operation_spec(name.strip("/")):
        return op
    raise RequestError(404, "unknown_op", f"No operation {name!r}; see /v1/ops.")


def find_tool_spec(tool_name: str) -> Operation | None:
    return next(
        (o for o in spec_operations().values() if o.tool_name == tool_name), None
    )


def job_deletes_data(op_name: str, raw_params: Mapping[str, Any]) -> bool:
    """Whether a recorded job's operation or parameters delete data it didn't
    make. Fails closed when a ``may_delete`` op's saved params can't be parsed."""
    if op_name in {REMOVE, REFERENCE_REMOVAL, "vep/delete"}:
        return True
    op = get_operation_spec(op_name)
    if op is None:
        return False
    if op.deletes:
        return True
    if not op.may_delete:
        return False
    if any(bool(raw_params.get(f.name)) for f in op.fields() if f.spec.deletes):
        return True
    try:
        return params_from_json(op, dict(raw_params)).deletes_data()
    except RequestError:
        return True
