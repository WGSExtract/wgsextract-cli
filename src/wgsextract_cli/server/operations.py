"""The operations the server offers: every function of the typed API that takes
a ``Params`` and returns a ``Result``, with request checking and the folders
requests may name."""

from __future__ import annotations

import functools
import inspect
import os
import re
import typing
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any

from wgsextract_cli.api._params import (
    UNSET,
    ParamField,
    Params,
    json_schema,
    param_fields,
    with_config_defaults,
)
from wgsextract_cli.api._runtime import READ_ONLY_COMMANDS
from wgsextract_cli.api._specs._server_bam import REMOVE
from wgsextract_cli.commands._certification import (
    Certification,
    command_certification,
    tested,
)
from wgsextract_cli.core.folder_scope import FolderScope, PathRefusal
from wgsextract_cli.core.folder_scope import is_network_path as is_network_path
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.remote_input import is_url
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.policy import destructive_policy

from .transport import Error, Kind, OperationDescription, OperationSummary

_DESTRUCTIVE_POLICY = destructive_policy()

# Quick reads that describe a sample or the reference library; everything else
# makes new files, takes longer or changes what is recorded about a sample, so
# MCP offers it only with --allow-jobs.
QUERIES = READ_ONLY_COMMANDS
REFERENCE_REMOVAL = "ref/library-delete"
_BAM_UNALIGN_OUTPUT_FIELDS = ("r1", "r2", "se")


def _is_bare_output_name(text: str, pathmod: Any = os.path) -> bool:
    if not text or "\0" in text or text.startswith("~") or text in {".", ".."}:
        return False
    drive, _ = pathmod.splitdrive(text)
    return not (
        "/" in text
        or "\\" in text
        or pathmod.isabs(text)
        or bool(drive)
        or is_network_path(text)
    )


def resolved_fastq_outputs(
    params: Params | Mapping[str, Any],
    *,
    command: str | None = None,
    pathmod: Any = os.path,
) -> tuple[tuple[str, str], ...]:
    """Return ``(field, resolved_path)`` pairs for ``bam unalign`` FASTQ outputs.

    Bare file names (and omitted ``r1``/``r2`` defaults) resolve inside ``outdir``.
    """
    resolved_command = (
        command if command is not None else getattr(params, "COMMAND", None)
    )
    if resolved_command != "bam unalign":
        return ()

    def _get(name: str) -> Any:
        return (
            params.get(name)
            if isinstance(params, Mapping)
            else getattr(params, name, None)
        )

    outdir = _get("outdir")
    input_path = _get("input")
    stem = (
        input_stem(pathmod.basename(os.fspath(input_path)))
        if input_path is not None
        else None
    )
    defaults = (
        {"r1": f"{stem}_R1.fastq.gz", "r2": f"{stem}_R2.fastq.gz"}
        if stem is not None
        else {}
    )
    resolved: list[tuple[str, str]] = []
    for field in _BAM_UNALIGN_OUTPUT_FIELDS:
        raw = _get(field)
        value = raw if isinstance(raw, str) and raw else defaults.get(field)
        if not value:
            continue
        if _is_bare_output_name(value, pathmod):
            if outdir is None:
                continue
            resolved.append((field, pathmod.join(os.fspath(outdir), value)))
        else:
            resolved.append((field, value))
    return tuple(resolved)


# What follows the contig of an interval (chr1:1-100, X:1,000-): a drive
# letter followed by it on Windows is still a region, not a file path.
_INTERVAL_END = re.compile(r"(?:\d[\d,]*(-[\d,]*)?|-\d[\d,]*)")


class RequestError(Exception):
    """A request the server refuses: ``status`` is its HTTP status and
    ``code`` a stable machine-readable reason."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code

    def to_dict(self) -> Error:
        return {"error": {"code": self.code, "message": str(self)}}


@dataclass(frozen=True)
class Operation:
    """One API function: ``name`` is its CLI command path ("call/small")."""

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
        """The MCP tool name: ``call_small``."""
        return self.name.replace("/", "_").replace("-", "_")

    @property
    def summary(self) -> str:
        doc = inspect.getdoc(self.params) or ""
        return " ".join(doc.split("\n\n")[0].split()).replace("``", "`")

    def without_retired(self, values: dict[str, Any]) -> dict[str, Any]:
        """``values`` without a ``download`` flag this operation no longer
        takes: jobs saved before #2609 recorded one for microarray."""
        if "download" in values and not any(
            f.name == "download" for f in param_fields(self.params)
        ):
            return {k: v for k, v in values.items() if k != "download"}
        return values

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


@functools.cache
def operations() -> dict[str, Operation]:
    """Every operation, by name, in the API's order."""
    from wgsextract_cli import api
    from wgsextract_cli.api import _server_bam

    groups = [
        value
        for name in api.__all__
        if isinstance(value := getattr(api, name), ModuleType)
    ]
    return {
        name: operation
        for module in (*groups, _server_bam)
        for name, operation in _module_operations(module).items()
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


def find_tool(tool_name: str) -> Operation | None:
    return next((o for o in operations().values() if o.tool_name == tool_name), None)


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


def reject_parent_components(path: str | Path, *, field: str | None = None) -> None:
    if ".." in Path(path).parts:
        message = (
            f"{field!r} must not contain a '..' component."
            if field is not None
            else "Paths must not contain a '..' parent component."
        )
        raise RequestError(400, "usage", message)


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


class PathGuard(FolderScope):
    """Apply the shared path policy to typed server requests."""

    def __init__(
        self,
        roots: Iterable[str | os.PathLike[str]],
        *,
        files: Iterable[str | os.PathLike[str]] = (),
        allow_destructive: bool = _DESTRUCTIVE_POLICY.default_allow_destructive,
        allow_reference_removal: bool = _DESTRUCTIVE_POLICY.default_allow_reference_removal,
        catalog_root: Path | None = None,
        allow_adjacent_index_repair: bool = False,
        pathmod: Any = os.path,
    ) -> None:
        super().__init__(roots, files=files, pathmod=pathmod)
        self.allow_destructive = allow_destructive
        self.allow_reference_removal = allow_reference_removal
        self.catalog_root = catalog_root
        self.allow_adjacent_index_repair = allow_adjacent_index_repair

    def refusal(self, path: str | os.PathLike[str]) -> PathRefusal | None:
        refusal = super().refusal(path)
        if (
            refusal != "outside"
            or self.catalog_root is None
            or self.pathmod is not os.path
        ):
            return refusal
        raw = os.fspath(path)
        if "\0" in raw or is_network_path(raw):
            return refusal
        text = os.path.expanduser(raw)
        if is_network_path(text) or not os.path.isabs(text):
            return refusal
        from .library_mygenomes import catalogued_allowed_paths

        allowed = catalogued_allowed_paths(self.catalog_root)
        if not allowed:
            return refusal
        exact = frozenset(self._lexical(item) for item in allowed)
        if self._allows_exact_file(text, exact):
            return None
        return refusal

    def allows_in_roots(self, path: str | os.PathLike[str]) -> bool:
        """Whether ``path`` is inside ``self.roots`` (ignoring catalogued external files)."""
        return self.refusal_in_roots(path) is None

    def allows_adjacent_index_write(self, path: str | os.PathLike[str]) -> bool:
        """Whether ``path`` may have an adjacent index written beside it.

        Directory-root authorization always allows writes inside ``self.roots``.
        Outside ``self.roots``, adjacent index repair requires the explicit
        ``allow_adjacent_index_repair`` permission and a canonical catalogued
        indexable genome file — never a read-only exact-file grant.
        """
        raw = os.fspath(path)
        if "\0" in raw or is_network_path(raw):
            return False
        text = self.pathmod.expanduser(raw)
        if is_network_path(text) or not self.pathmod.isabs(text):
            return False
        parent = self.pathmod.dirname(self._lexical(text))
        if (
            self.refusal_in_roots(text) is None
            and self.refusal_in_roots(parent) is None
        ):
            return True
        if (
            not self.allow_adjacent_index_repair
            or self.catalog_root is None
            or self.pathmod is not os.path
        ):
            return False
        from .library_mygenomes import catalogued_indexable_paths

        indexable = catalogued_indexable_paths(self.catalog_root)
        if not indexable:
            return False
        exact = frozenset(self._lexical(item) for item in indexable)
        return self._allows_exact_file(text, exact)

    def catalogued_files(self) -> list[str]:
        """Exact canonical external file paths allowed for read inputs only."""
        extra: set[str] = set(self.files)
        if self.catalog_root is not None:
            from .library_mygenomes import catalogued_allowed_paths

            extra.update(catalogued_allowed_paths(self.catalog_root))
        return sorted(extra)

    def _raise_refusal(self, name: str, text: str, refusal: PathRefusal | None) -> None:
        if refusal == "nul":
            raise RequestError(400, "usage", f"{name!r} contains a NUL character.")
        if refusal == "relative":
            expanded = self.pathmod.expanduser(text)
            raise RequestError(
                400, "usage", f"{name!r} must be an absolute path, not {expanded!r}."
            )
        if refusal == "outside":
            raise RequestError(
                403,
                "path_not_allowed",
                f"{name!r}: {text} is outside the folders this server may use "
                "(serve --allow DIR, or config server_allowed_paths).",
            )

    def check_path(self, name: str, value: str | os.PathLike[str]) -> None:
        text = os.fspath(value)
        self._raise_refusal(name, text, self.refusal(text))

    def check_root_path(self, name: str, value: str | os.PathLike[str]) -> None:
        """Require ``value`` to be inside directory ``self.roots`` (not catalogued files)."""
        text = os.fspath(value)
        self._raise_refusal(name, text, self.refusal_in_roots(text))

    def check_output_path(self, name: str, value: str | os.PathLike[str]) -> None:
        text = os.fspath(value)
        self._raise_refusal(name, text, self.refusal_in_roots(text))
        if self.pathmod is os.path and Path(text).is_symlink():
            raise RequestError(
                403,
                "path_not_allowed",
                f"{name!r}: {text} is a symbolic link and cannot be overwritten.",
            )

    def check(self, params: Params) -> Params:
        self.check_request(params)
        return self.check_locations(params)

    def check_request(self, params: Params) -> None:
        """Check user-supplied paths and permissions before resolving defaults."""
        if params.deletes_data() and not (
            self.allow_destructive
            or (
                self.allow_reference_removal
                and params.COMMAND.replace(" ", "/") == REFERENCE_REMOVAL
            )
        ):
            raise RequestError(
                403,
                _DESTRUCTIVE_POLICY.destructive_disabled_code,
                f"{params.COMMAND} would delete data; the server does that only "
                "when started with serve --allow-destructive.",
            )
        if (
            params.COMMAND.replace(" ", "/") == REFERENCE_REMOVAL
            and not self.allow_destructive
            and not getattr(params, "expected", None)
        ):
            raise RequestError(
                400,
                "usage",
                "Confirm the current catalog entry with its removal token.",
            )
        self._check_paths(params)

    def check_locations(self, params: Params) -> Params:
        """Check effective paths after the caller has authorized the operation."""
        self._check_paths(params)
        params = with_config_defaults(params, only={"outdir"})
        self.check_effective_locations(params)
        return params

    def check_effective_locations(self, params: Params) -> None:
        """Check the resolved public paths and those implied by the operation."""
        self.check_explicit_locations(params)
        self.check_implied_locations(params)

    def check_explicit_locations(self, params: Params) -> None:
        """Check explicit path fields without expanding implied paths."""
        self._check_paths(params)

    def check_implied_locations(self, params: Params) -> None:
        """Check paths implied by the operation beyond its explicit fields."""
        for name, path in params.implied_paths():
            if name == "output":
                self.check_root_path(name, path)
            else:
                self.check_path(name, path)

    def _check_paths(self, params: Params) -> None:
        bam_unalign = params.COMMAND == "bam unalign"
        for item in param_fields(type(params)):
            value = getattr(params, item.name)
            for path in value if isinstance(value, tuple) else (value,):
                if isinstance(path, Path):
                    if item.spec.writes or item.name == "output":
                        self.check_root_path(item.name, path)
                    else:
                        self.check_path(item.name, path)
                elif (
                    bam_unalign
                    and item.name in _BAM_UNALIGN_OUTPUT_FIELDS
                    and isinstance(path, str)
                ):
                    self._check_output_name(item.name, path)
                elif isinstance(path, str) and item.spec.splits:
                    for one in item.spec.splits(params, path):
                        self._check_text(item.name, one)
                elif isinstance(path, str) and item.spec.may_name_file:
                    self._check_text(item.name, path)
                elif isinstance(path, str) and item.spec.expression and "@" in path:
                    raise RequestError(
                        403,
                        "path_not_allowed",
                        f"{item.name!r}: a server request can't read a file "
                        "with an @FILE operand.",
                    )
        if params.COMMAND in {"vcf index", "reads index"}:
            field_name, chosen = (
                ("vcf_input", getattr(params, "vcf_input", None))
                if getattr(params, "vcf_input", None) is not None
                else ("input", getattr(params, "input", None))
            )
            if isinstance(chosen, Path) and not self.allows_adjacent_index_write(
                chosen
            ):
                self._raise_refusal(field_name, os.fspath(chosen), "outside")
        elif params.COMMAND in {"vcf unindex", "reads unindex"}:
            field_name, chosen = (
                ("vcf_input", getattr(params, "vcf_input", None))
                if getattr(params, "vcf_input", None) is not None
                else ("input", getattr(params, "input", None))
            )
            if isinstance(chosen, Path):
                self.check_root_path(field_name, chosen)
                self.check_root_path(
                    field_name,
                    self.pathmod.dirname(
                        self._lexical(self.pathmod.expanduser(os.fspath(chosen)))
                    ),
                )
        if bam_unalign and getattr(params, "outdir", None) is not None:
            for name, resolved in resolved_fastq_outputs(params, pathmod=self.pathmod):
                self.check_output_path(name, resolved)

    def _check_output_name(self, name: str, text: str) -> None:
        """Check an output file name that resolves inside ``outdir`` when bare."""
        if text.startswith("~"):
            raise RequestError(
                400, "usage", f"{name!r}: name a file by its absolute path, not ~."
            )
        if text in {".", ".."}:
            raise RequestError(400, "usage", f"{name!r}: name a file, not {text!r}.")
        if not _is_bare_output_name(text, self.pathmod):
            self.check_output_path(name, text)

    def _check_text(self, name: str, text: str) -> None:
        """A text value that names a file when one exists there (a BED file
        given as a region): written like a path, it must be an allowed one;
        a bare name must not be a file in the server's working folder.
        On Windows an interval such as ``X:1-100`` counts as a bare name, so
        it is refused only when a file of that name exists."""
        pathmod = self.pathmod
        if text.startswith("~"):
            # The command would use it literally: a `~` folder here.
            raise RequestError(
                400, "usage", f"{name!r}: name a file by its absolute path, not ~."
            )
        drive, rest = pathmod.splitdrive(text)
        if (
            "/" in text
            or "\\" in text
            or pathmod.isabs(text)
            # D:evil.bam is in D's working folder; X:1-100 is an interval.
            or (drive and not _INTERVAL_END.fullmatch(rest))
            or is_network_path(text)
        ):
            self.check_path(name, text)
        elif pathmod.exists(text):
            raise RequestError(
                400, "usage", f"{name!r}: name a file by its absolute path."
            )
