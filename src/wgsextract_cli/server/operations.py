"""The operations the server offers: every function of the typed API that takes
a ``Params`` and returns a ``Result``, with request checking and the folders
requests may name."""

from __future__ import annotations

import functools
import inspect
import typing
from collections.abc import Callable
from importlib import import_module
from types import ModuleType

from wgsextract_cli.api._params import Params
from wgsextract_cli.core.results import CommandResult

from .operation_specs import job_deletes_data as job_deletes_data
from .path_guard import (
    QUERIES as QUERIES,
)
from .path_guard import (
    REFERENCE_REMOVAL as REFERENCE_REMOVAL,
)
from .path_guard import (
    Operation as Operation,
)
from .path_guard import (
    PathGuard as PathGuard,
)
from .path_guard import (
    RequestError as RequestError,
)
from .path_guard import (
    expand_paths as expand_paths,
)
from .path_guard import (
    is_network_path as is_network_path,
)
from .path_guard import (
    params_from_json as params_from_json,
)
from .path_guard import (
    reject_parent_components as reject_parent_components,
)
from .path_guard import (
    resolved_fastq_outputs as resolved_fastq_outputs,
)
from .transport import Kind

# Explicit API group ownership lets single-operation requests load only their
# own group. The public catalog separately enumerates all API modules.
_OPERATION_GROUPS: dict[str, Callable[[], ModuleType]] = {
    "analyze": lambda: import_module("wgsextract_cli.api.analyze"),
    "ancestry": lambda: import_module("wgsextract_cli.api.ancestry"),
    "annotate": lambda: import_module("wgsextract_cli.api.annotate"),
    "bam": lambda: import_module("wgsextract_cli.api.bam"),
    "call": lambda: import_module("wgsextract_cli.api.call"),
    "consensus": lambda: import_module("wgsextract_cli.api.consensus"),
    "dev": lambda: import_module("wgsextract_cli.api.dev"),
    "example-genome": lambda: import_module("wgsextract_cli.api.examples"),
    "extract": lambda: import_module("wgsextract_cli.api.extract"),
    "fastq": lambda: import_module("wgsextract_cli.api.fastq"),
    "health": lambda: import_module("wgsextract_cli.api.health"),
    "info": lambda: import_module("wgsextract_cli.api.info"),
    "lineage": lambda: import_module("wgsextract_cli.api.lineage"),
    "lookup": lambda: import_module("wgsextract_cli.api.lookup"),
    "methylation": lambda: import_module("wgsextract_cli.api.methylation"),
    "microarray": lambda: import_module("wgsextract_cli.api.microarray"),
    "mygenomes": lambda: import_module("wgsextract_cli.api.mygenomes"),
    "pet-align": lambda: import_module("wgsextract_cli.api.pet"),
    "qc": lambda: import_module("wgsextract_cli.api.qc"),
    "raw": lambda: import_module("wgsextract_cli.api.raw"),
    "reads": lambda: import_module("wgsextract_cli.api.reads"),
    "ref": lambda: import_module("wgsextract_cli.api.ref"),
    "report": lambda: import_module("wgsextract_cli.api.report"),
    "sample": lambda: import_module("wgsextract_cli.api.sample"),
    "sign": lambda: import_module("wgsextract_cli.api.sign"),
    "tools": lambda: import_module("wgsextract_cli.api.tools"),
    "vcf": lambda: import_module("wgsextract_cli.api.vcf"),
    "vep": lambda: import_module("wgsextract_cli.api.vep"),
    "_server_bam": lambda: import_module("wgsextract_cli.api._server_bam"),
}
_OPERATION_GROUP_ALIASES = {"report-delta": "report"}


@functools.cache
def _module_operations(module: ModuleType) -> dict[str, Operation]:
    found: dict[str, Operation] = {}
    for name, function in vars(module).items():
        if (
            name.startswith("_")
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
        kind: Kind = "query" if cls.COMMAND in QUERIES else "job"
        found[op_name] = Operation(op_name, cls, function, kind)
    return found


@functools.cache
def operations() -> dict[str, Operation]:
    """Every operation, by name, in the API's order."""
    return {
        name: operation
        for load in _OPERATION_GROUPS.values()
        for name, operation in _module_operations(load()).items()
    }


def get_operation(path: str) -> Operation | None:
    """Resolve one canonical operation name without loading the full catalog."""
    group = path.partition("/")[0]
    group = _OPERATION_GROUP_ALIASES.get(group, group)
    if load := _OPERATION_GROUPS.get(group):
        if op := _module_operations(load()).get(path):
            return op
    if group == "bam":
        return _module_operations(_OPERATION_GROUPS["_server_bam"]()).get(path)
    return None


def find(name: str) -> Operation:
    if op := get_operation(name.strip("/")):
        return op
    raise RequestError(404, "unknown_op", f"No operation {name!r}; see /v1/ops.")


def find_tool(tool_name: str) -> Operation | None:
    return next((o for o in operations().values() if o.tool_name == tool_name), None)
