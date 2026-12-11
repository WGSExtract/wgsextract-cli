"""Find one operation by name and validate its typed parameters."""

from __future__ import annotations

import functools
import inspect
import os
import typing
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any

from wgsextract_cli.api._params import (
    UNSET,
    ParamField,
    Params,
    param_fields,
)
from wgsextract_cli.api._schema import json_schema
from wgsextract_cli.api._specs._server_bam import REMOVE
from wgsextract_cli.commands._certification import (
    Certification,
    command_certification,
    tested,
)
from wgsextract_cli.core.command_execution import READ_ONLY_COMMANDS
from wgsextract_cli.core.remote_input import is_url
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError

from .request_validation import (
    REFERENCE_REMOVAL,
    RequestError,
    reject_parent_components,
)
from .transport import Kind, OperationDescription, OperationSummary

# Quick reads that describe a sample or the reference library; everything else
# makes new files, takes longer or changes what is recorded about a sample, so
# MCP offers it only with --allow-jobs.
QUERIES = READ_ONLY_COMMANDS


@dataclass(frozen=True)
class Operation:
    """One API function: ``name`` is its CLI command path ("vcf/snp")."""

    name: str
    params: type[Params]
    run: Callable[..., CommandResult]
    kind: Kind

    @property
    def command(self) -> str:
        return self.params.COMMAND

    @property
    def certification(self) -> Certification:
        path = self.params.certification_path()
        if not path:
            return tested("2026-12-03", "test_server_conversion.py")
        return command_certification(path)

    def describe_run(self) -> str:
        if not self.params.certification_path():
            return (
                f"Requires this server's job history. {self.certification.describe()}"
            )
        return f"Runs `wgsextract {self.command}` as a {self.kind}. {self.certification.describe()}"

    @property
    def tool_name(self) -> str:
        """The MCP tool name: ``vcf_snp``."""
        return self.name.replace("/", "_").replace("-", "_")

    @property
    def summary(self) -> str:
        doc = inspect.getdoc(self.params) or ""
        return " ".join(doc.split("\n\n")[0].split()).replace("``", "`")

    def fields(self, *, read_only: bool = False) -> tuple[ParamField, ...]:
        """The fields a request may set; ``read_only`` leaves out those that
        make the operation save files."""
        return tuple(
            f
            for f in param_fields(self.params)
            if not f.spec.local_only and not (read_only and f.spec.writes)
        )

    def schema(self, *, read_only: bool = False) -> dict[str, Any]:
        """The JSON Schema of a request's parameters."""
        from wgsextract_cli.api import _ui_schema

        schema = json_schema(self.params)
        schema.pop("$schema", None)
        allowed = {f.name: f for f in self.fields(read_only=read_only)}
        schema["properties"] = {
            k: {
                **v,
                **(
                    {"x-ui-path-kind": allowed[k].spec.path}
                    if allowed[k].spec.path
                    else {}
                ),
                **_ui_schema.field_annotations(
                    self.command,
                    k,
                    required=allowed[k].required,
                    help_text=allowed[k].spec.description,
                    declaration=self.params.UI_FIELDS.get(k),
                ),
            }
            for k, v in schema["properties"].items()
            if k in allowed
        }
        schema["x-ui-groups"] = _ui_schema.groups(schema["properties"])
        exclusive_groups: dict[str, list[list[str]]] = {}
        for field in allowed.values():
            if group := field.spec.exclusive:
                exclusive_groups.setdefault(group, []).append([field.name])
        manual_group = [
            [name for name in choice if name in allowed]
            for choice in self.params.UI_INPUT_ALTERNATIVES
            if choice[0] in allowed
        ]
        groups = [
            group
            for group in [*exclusive_groups.values(), manual_group]
            if len(group) > 1
        ]
        if groups:
            schema["x-ui-input-alternatives"] = groups
        schema["required"] = [k for k in schema["required"] if k in allowed]
        return schema

    def request_values(self, params: Params) -> dict[str, Any]:
        """Transport the checked values without host-only configuration fields."""
        values = params.to_dict()
        return {
            item.name: values[item.name]
            for item in self.fields()
            if item.name not in params._config_default_fields or item.name == "outdir"
        }

    def read_only_values(self) -> dict[str, Any]:
        """What a read-only server sets, so the operation saves nothing."""
        return {
            f.name: f.safe_value
            for f in param_fields(self.params)
            if f.spec.safe_value is not UNSET
        }

    @property
    def deletes(self) -> bool:
        """Whether the operation always deletes data it didn't make."""
        return self.params.DELETES

    @property
    def may_delete(self) -> bool:
        """Whether some request to it deletes data it didn't make."""
        return self.deletes or any(f.spec.deletes for f in self.fields())

    def describe(self) -> OperationSummary:
        out: OperationSummary = {
            "op": self.name,
            "kind": self.kind,
            "summary": self.summary,
            "certification": self.certification.level.value,
        }
        if self.may_delete:
            out["destructive"] = True
        return out

    def describe_http(self, allow_destructive: bool) -> OperationDescription:
        description = OperationDescription(
            **self.describe(),
            command=self.command,
            params=self.schema(),
            destructive_allowed=allow_destructive,
        )
        if self.name != REMOVE:
            description.pop("destructive_allowed")
        return description


# Explicit API group ownership lets single-operation requests load only their
# own group. The public catalog separately enumerates all API modules.
_OPERATION_GROUPS: dict[str, Callable[[], ModuleType]] = {
    "analyze": lambda: import_module("wgsextract_cli.api.analyze"),
    "ancestry": lambda: import_module("wgsextract_cli.api.ancestry"),
    "annotate": lambda: import_module("wgsextract_cli.api.annotate"),
    "bam": lambda: import_module("wgsextract_cli.api.bam"),
    "call": lambda: import_module("wgsextract_cli.api.call"),
    "consensus": lambda: import_module("wgsextract_cli.api.consensus"),
    "deps": lambda: import_module("wgsextract_cli.api.deps"),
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
    "repair": lambda: import_module("wgsextract_cli.api.repair"),
    "report": lambda: import_module("wgsextract_cli.api.report"),
    "sample": lambda: import_module("wgsextract_cli.api.sample"),
    "sign": lambda: import_module("wgsextract_cli.api.sign"),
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


def job_deletes_data(op_name: str, raw_params: Mapping[str, Any]) -> bool:
    """Whether a recorded job's operation or parameters delete data it didn't
    make. Fails closed when a ``may_delete`` op's saved params can't be parsed."""
    if op_name in {REMOVE, REFERENCE_REMOVAL, "vep/delete"}:
        return True
    op = get_operation(op_name)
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


def params_from_json(op: Operation, data: object, *, read_only: bool = False) -> Params:
    """Build ``op``'s Params from a JSON object, checking names and types as
    the JSON Schema says. Raises ``RequestError`` for a bad request (400) or,
    when ``read_only``, one that would save files (403)."""
    if not isinstance(data, Mapping):
        raise RequestError(400, "usage", "The parameters must be a JSON object.")
    fields = {f.name: f for f in param_fields(op.params)}
    # A request may still use a field's former name.
    former = {old: f.name for f in fields.values() for old in f.spec.former_names}
    data = {former.get(str(key), str(key)): value for key, value in data.items()}
    missing = [f.name for f in op.fields() if f.required and f.name not in data]
    if missing:
        raise RequestError(
            400, "usage", f"Missing required parameter(s): {', '.join(missing)}."
        )
    values: dict[str, Any] = {}
    for key, value in data.items():
        item = fields.get(key)
        if item is None:
            known = ", ".join(f.name for f in op.fields())
            raise RequestError(
                400, "usage", f"Unknown parameter {key!r}; {op.name} takes: {known}."
            )
        if item.spec.local_only:
            raise RequestError(
                400,
                "usage",
                f"{key!r} can't be set by a server request; set it in config.toml "
                "or on the command line.",
            )
        if (
            read_only
            and item.spec.writes
            and value is not None
            and value != item.safe_value
        ):
            raise RequestError(
                403,
                "read_only",
                f"{key!r} saves files, which this read-only server doesn't do "
                "(serve --mcp --allow-jobs allows it).",
            )
        values[key] = _coerce(item, value)
    try:
        return op.params(**values)
    except UsageError as e:
        raise RequestError(400, "usage", str(e)) from None


def _coerce(item: ParamField, value: object) -> object:
    if value is None:
        if type(None) not in typing.get_args(item.type):
            raise _type_error(item, "set (it can't be null)")
        return None
    base = item.base_type
    if typing.get_origin(base) is tuple:
        element = typing.get_args(base)[0]
        if element is float:
            if not (isinstance(value, list) and all(_is_number(v) for v in value)):
                raise _type_error(item, "an array of numbers")
            return tuple(float(v) for v in value)
        if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise _type_error(item, "an array of strings")
        return tuple(_expand(item, v) for v in value)
    if item.spec.path or base is Path or base is str:
        if not isinstance(value, str):
            raise _type_error(item, "a string")
        if item.spec.path and is_url(value):
            # The server would fetch whatever a request names.
            raise RequestError(
                400, "usage", f"{item.name!r}: URLs are for the command line only."
            )
        return _expand(item, value)
    if base is bool:
        if not isinstance(value, bool):
            raise _type_error(item, "true or false")
        return value
    if base is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise _type_error(item, "an integer")
        return value
    if base is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _type_error(item, "a number")
        return float(value)
    return value


def expand_paths(op: Operation, data: Mapping[str, Any]) -> dict[str, Any]:
    """A request with ``~`` expanded in its path fields, as the operation
    will read them, for code that works on the request (job locks)."""
    fields = {f.name: f for f in param_fields(op.params)}
    expanded = dict(data)
    for key, value in data.items():
        item = fields.get(key)
        if item is None:
            continue
        if isinstance(value, str):
            expanded[key] = _expand(item, value)
        elif isinstance(value, list):
            expanded[key] = [
                _expand(item, v) if isinstance(v, str) else v for v in value
            ]
    return expanded


def _expand(item: ParamField, value: str) -> str:
    """A path field's ``~`` as the operation will read it, so the path checks
    see the folder it names."""
    if not item.spec.path:
        return value
    expanded = os.path.expanduser(value)
    reject_parent_components(expanded, field=item.name)
    return expanded


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _type_error(item: ParamField, expected: str) -> RequestError:
    return RequestError(400, "usage", f"{item.name!r} must be {expected}.")
