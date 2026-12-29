"""Parameter declarations: frozen dataclasses whose field metadata also drives
the CLI parser, the reference docs and (later) server-mode schemas."""

from __future__ import annotations

import argparse
import dataclasses
import inspect
import logging
import os
import re
import types
import typing
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import MISSING, dataclass
from pathlib import Path
from typing import Any, ClassVar, Literal, TypeVar

from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.remote_input import is_url
from wgsextract_cli.core.settings_schema import SETTINGS
from wgsextract_cli.core.utils import UsageError

PathKind = Literal["file", "directory", "file_or_directory"]
# extend: like append, and one flag may also take several values (--file a b).
Action = Literal["store", "store_true", "append", "extend", "boolean_optional"]
SampleRole = Literal["input_selector", "output_label"]

_SPEC = "wgsextract_param"
# ParamSpec.safe_value not given: the field's default saves nothing.
UNSET: Any = object()

P = TypeVar("P", bound="Params")


@dataclass(frozen=True)
class ParamSpec:
    """How one Params field is documented and exposed on the command line.

    ``shared`` fields (``--input``, ``--ref``, ``--outdir``, ``--threads``) are
    global options every command parser already has; the generator doesn't add
    them again. ``config_key`` names the config.toml setting a ``None`` value
    falls back to. ``required_message`` is the usage error raised when a
    required value is missing on the command line. ``local_only`` fields are
    set only on the command line, in config.toml or by a Python caller, never
    by a server request: their value names a program to run, or a file the
    server's path checks can't see. ``writes`` fields make a command that
    otherwise only reads save files, unless they hold their ``safe_value``
    (default: the field's default); a read-only server leaves them out and
    uses that value. ``may_name_file`` text fields (a region) may instead
    name a file; the server path-checks values written like a path. A
    ``splits`` one is a list, any item of which may name a file: ``splits``
    is the function ``(params, text) -> items`` the command splits it with,
    and the server checks every item. ``minimum`` is the least number a
    numeric field (or each element of a tuple one) may hold.
    ``expression`` text fields are bcftools expressions, which read the file
    an ``@FILE`` operand names; the server refuses those. A ``url`` path
    field may instead hold an http(s) URL, kept as text; only the command
    line and Python callers may pass one, never a server request.
    A true ``deletes`` field makes the command delete data it didn't make
    (gene maps, an index); a server refuses that unless allowed.
    A ``positional`` field is a positional CLI argument named by ``metavar``;
    a tuple one takes one or more values, as does an option whose type is a
    variable-length tuple (``tuple[Path, ...]``); a ``remainder`` one takes
    every argument after it, options included (a command line to check,
    after ``--``). ``group`` (title, description) puts
    the option in that section of the command's help. ``hidden_flags`` are
    old spellings of the option the CLI still accepts but its help leaves out,
    and ``former_names`` old names of the field a server request may still use.
    ``sample_role`` distinguishes a sample selector from a label written to
    the output; Library lineage treats unclassified values as selectors.
    """

    help: str | None = None
    flags: tuple[str, ...] = ()
    metavar: str | tuple[str, ...] | None = None
    choices: tuple[Any, ...] | None = None
    path: PathKind | None = None
    shared: bool = False
    action: Action = "store"
    cli_type: Callable[[str], Any] | None = None
    exclusive: str | None = None
    dest: str | None = None
    config_key: str | None = None
    required_message: str | None = None
    doc: str | None = None
    local_only: bool = False
    writes: bool = False
    safe_value: Any = UNSET
    may_name_file: bool = False
    splits: Callable[[Any, str], list[str]] | None = None
    minimum: float | None = None
    expression: bool = False
    deletes: bool = False
    positional: bool = False
    remainder: bool = False
    group: tuple[str, str | None] | None = None
    hidden_flags: tuple[str, ...] = ()
    url: bool = False
    former_names: tuple[str, ...] = ()
    sample_role: SampleRole | None = None
    # The value a bare flag stores (``--closest`` alone means 10).
    bare_value: Any = UNSET

    @property
    def description(self) -> str:
        """API documentation: ``doc``, else the CLI help."""
        return plain_help(self.doc or self.help)


def param(
    default: Any = MISSING,
    *,
    help: str | None = None,
    flags: tuple[str, ...] = (),
    metavar: str | tuple[str, ...] | None = None,
    choices: tuple[Any, ...] | None = None,
    path: PathKind | None = None,
    shared: bool = False,
    action: Action | None = None,
    cli_type: Callable[[str], Any] | None = None,
    exclusive: str | None = None,
    dest: str | None = None,
    config_key: str | None = None,
    required_message: str | None = None,
    doc: str | None = None,
    local_only: bool = False,
    writes: bool = False,
    safe_value: Any = UNSET,
    may_name_file: bool = False,
    splits: Callable[[Any, str], list[str]] | None = None,
    minimum: float | None = None,
    expression: bool = False,
    deletes: bool = False,
    positional: bool = False,
    remainder: bool = False,
    group: tuple[str, str | None] | None = None,
    hidden_flags: tuple[str, ...] = (),
    url: bool = False,
    former_names: tuple[str, ...] = (),
    sample_role: SampleRole | None = None,
    bare_value: Any = UNSET,
) -> Any:
    """Declare a Params field; omit ``default`` for a required one.

    ``help`` is the CLI help text (an argparse %-template); ``doc`` documents
    the field for API users where the CLI help is missing or CLI-specific.
    """
    if config_key is not None and config_key not in SETTINGS:
        raise ValueError(f"config_key {config_key!r} is not a config.toml setting.")
    spec = ParamSpec(
        help=help,
        flags=flags,
        metavar=metavar,
        choices=choices,
        path=path,
        shared=shared,
        action=action or "store",
        cli_type=cli_type,
        exclusive=exclusive,
        dest=dest,
        config_key=config_key,
        required_message=required_message,
        doc=doc,
        local_only=local_only,
        writes=writes or safe_value is not UNSET,
        safe_value=safe_value,
        may_name_file=may_name_file or splits is not None,
        splits=splits,
        minimum=minimum,
        expression=expression,
        deletes=deletes,
        positional=positional or remainder,
        remainder=remainder,
        group=group,
        hidden_flags=hidden_flags,
        url=url,
        former_names=former_names,
        sample_role=sample_role,
        bare_value=bare_value,
    )
    return dataclasses.field(default=default, metadata={_SPEC: spec})


@dataclass(frozen=True)
class ParamField:
    """A Params field with its resolved type and spec."""

    name: str
    type: Any
    spec: ParamSpec
    default: Any
    required: bool

    @property
    def dest(self) -> str:
        return self.spec.dest or self.name

    @property
    def safe_value(self) -> Any:
        """For a ``writes`` field, the value that saves nothing."""
        return self.default if self.spec.safe_value is UNSET else self.spec.safe_value

    @property
    def flags(self) -> tuple[str, ...]:
        if self.spec.positional:
            return (str(self.spec.metavar or self.name.upper()),)
        return self.spec.flags or ("--" + self.name.replace("_", "-"),)

    @property
    def base_type(self) -> Any:
        """The annotation without ``| None``."""
        args = [a for a in typing.get_args(self.type) if a is not type(None)]
        if _is_union(self.type) and len(args) == 1:
            return args[0]
        return self.type

    @property
    def tuple_length(self) -> int | None:
        """How many values a fixed-length tuple field (``tuple[float, float]``)
        holds; None for any other field."""
        return fixed_length(self.base_type)


def fixed_length(tp: Any) -> int | None:
    """The length of a fixed-length tuple type, else None."""
    args = typing.get_args(tp)
    if typing.get_origin(tp) is not tuple or not args or Ellipsis in args:
        return None
    return len(args)


def _is_union(tp: Any) -> bool:
    return typing.get_origin(tp) in (typing.Union, types.UnionType)


@dataclass(frozen=True, kw_only=True)
class Params:
    """Base class of every operation's parameters.

    Subclasses are frozen, keyword-only dataclasses. ``COMMAND`` names the CLI
    command ("call small") and becomes the result's ``command`` and the server's
    operation name; ``CLI_COMMAND`` is how the CLI runs an operation whose
    ``COMMAND`` differs from its CLI invocation. Path fields accept
    ``str`` or ``os.PathLike`` and are stored as ``Path`` (an empty string is
    ``None``); ``choices`` are checked on construction. A ``LOCAL_ONLY``
    operation is not offered by the server: it fetches any URL or changes
    config.toml. ``WRITES_BESIDE`` names the path field an operation writes
    beside when it has no ``outdir`` (config output_directory doesn't apply).
    ``SAVES_IN_WORKING_FOLDER``: with no ``outdir`` the command saves in the
    working folder rather than beside its input. A ``DELETES`` operation
    deletes data it didn't make (an index, a sample's settings), which a
    server does only when allowed. ``ATOMIC_WRITES`` names ``writes`` fields
    whose saves are atomic and the same from any run (a cache), so a
    read-only library call making them still runs beside others.
    """

    network: str | None = param(
        None,
        help="Outbound network mode; server jobs cannot relax the server's mode.",
        choices=NETWORK_MODES,
        shared=True,
    )
    allow_large_download: bool = param(
        False,
        help="Confirm bulk transfers in low network mode; other opt-ins still apply.",
        action="store_true",
        shared=True,
    )

    COMMAND: ClassVar[str] = ""
    CLI_COMMAND: ClassVar[str] = ""
    CLI_INPUT_SCHEMA: ClassVar[bool] = True
    # Field name -> (group ID, fallback label, order in group, advanced).
    UI_FIELDS: ClassVar[Mapping[str, tuple[str, str, int, bool]]] = {}
    UI_INPUT_ALTERNATIVES: ClassVar[tuple[tuple[str, ...], ...]] = ()

    LOCAL_ONLY: ClassVar[bool] = False
    # Keep raw invocation and input paths out of logs/results for cohort data.
    PRIVATE_PROVENANCE: ClassVar[bool] = False
    DELETES: ClassVar[bool] = False
    WRITES_BESIDE: ClassVar[str] = ""
    SAVES_IN_WORKING_FOLDER: ClassVar[bool] = False
    ATOMIC_WRITES: ClassVar[frozenset[str]] = frozenset()
    _config_default_fields: ClassVar[frozenset[str]] = frozenset()
    VCF_INPUT_OVERRIDES_INPUT: ClassVar[bool] = False

    @classmethod
    def certification_path(cls) -> str:
        """Canonical command whose certification applies to these parameters."""
        return (cls.CLI_COMMAND or cls.COMMAND).partition(" --")[0]

    def explicitly_set(self, name: str) -> bool:
        """Whether a nonempty value came from the caller, not config defaults."""
        return (
            getattr(self, name) is not None and name not in self._config_default_fields
        )

    def deletes_data(self) -> bool:
        """Whether running these parameters deletes data the command didn't
        make: a ``DELETES`` operation, or a true ``deletes`` field."""
        return self.DELETES or any(
            item.spec.deletes and getattr(self, item.name)
            for item in param_fields(type(self))
        )

    @classmethod
    def output_directory_inputs(cls, values: Mapping[str, Any]) -> list[Any] | None:
        """Override when default output-folder inference uses custom input syntax."""
        del values
        return None

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        """(field, path) for each path the operation derives from its fields,
        such as the library a FASTA's folder implies; the server checks them
        as it checks the fields."""
        return iter(())

    def write_folders(self) -> Iterator[Path]:
        """Folders the operation saves files in besides its outdir (the
        library an installer writes); the server doesn't run two jobs that
        write the same folder at once."""
        return iter(())

    @classmethod
    def prepare_cli_args(
        cls, args: argparse.Namespace | Any, explicit_dests: Collection[str]
    ) -> None:
        """Clear inherited CLI config defaults that do not apply to the chosen mode."""
        del args, explicit_dests

    def ignored_config_fields(self) -> frozenset[str]:
        """Config-backed fields that do not apply to this parameter selection."""
        return frozenset()

    def preflight(self) -> None:
        """Refuse a run before anything is written, its output folder
        included, as the CLI does before dispatch (an opt-in not given)."""

    def ignored_config_defaults(self) -> Collection[str]:
        """Field names whose config.toml default does not apply to this mode."""
        return ()

    @classmethod
    def read_only_allows(cls, field: str, values: Mapping[str, Any]) -> bool:
        """Whether a ``writes`` field is non-writing given the other request values."""
        del field, values
        return False

    def read_only_overrides(self, *, allow_io: bool = False) -> dict[str, Any] | None:
        """Override safe_value defaults for read-only server mode, or None to use all safe_values."""
        del allow_io
        return None

    def __post_init__(self) -> None:
        for item in param_fields(type(self)):
            value = getattr(self, item.name)
            if item.spec.url and isinstance(value, str) and is_url(value):
                pass  # Path() would fold its "//".
            elif item.spec.path and isinstance(value, (str, os.PathLike)):
                value = Path(value) if os.fspath(value) else None
                object.__setattr__(self, item.name, value)
            elif item.spec.path and isinstance(value, (tuple, list)):
                value = tuple(Path(v) for v in value)
                object.__setattr__(self, item.name, value)
            if item.required and value is None:
                raise UsageError(
                    item.spec.required_message or f"{item.flags[0]} required."
                )
            if value is None and type(None) not in typing.get_args(item.type):
                raise UsageError(f"{item.flags[0]} can't be empty.")
            length = item.tuple_length
            if length is not None and value is not None:
                if not isinstance(value, (tuple, list)) or len(value) != length:
                    raise UsageError(f"{item.flags[0]} takes {length} values.")
                value = tuple(value)
                object.__setattr__(self, item.name, value)
            if item.spec.minimum is not None and value is not None:
                for one in value if isinstance(value, tuple) else (value,):
                    if isinstance(one, int | float) and not one >= item.spec.minimum:
                        raise UsageError(
                            f"{item.flags[0]} must be at least "
                            f"{item.spec.minimum:g}, not {one!r}."
                        )
            if item.name == "region" and isinstance(value, str):
                _check_region_items(self, item, value)
            if item.spec.choices is not None and value is not None:
                values = value if isinstance(value, tuple) else (value,)
                for one in values:
                    if one not in item.spec.choices:
                        allowed = ", ".join(map(str, item.spec.choices))
                        raise UsageError(
                            f"{item.flags[0]} must be one of {allowed}, not {one!r}."
                        )

    def to_dict(self) -> dict[str, Any]:
        """The parameters as JSON-ready values (paths as strings)."""
        out: dict[str, Any] = {}
        for item in param_fields(type(self)):
            out[item.name] = _plain(getattr(self, item.name))
        return out


def _check_region_items(params: Params, item: ParamField, value: str) -> None:
    """Commands pass a ``region`` field's items (contigs, intervals or BED
    files) to tools as arguments, so an item can't start with ``-`` and be
    read as an option. Items are split as the command splits them, else on
    commas and whitespace."""
    splits = item.spec.splits
    items = splits(params, value) if splits else re.split(r"[,\s]+", value)
    for one in items:
        if one.startswith("-"):
            raise UsageError(
                f"{item.flags[0]}: {one!r} isn't a region; a region or BED file "
                "can't start with '-'."
            )


def _plain(value: Any) -> Any:
    """Paths as strings and tuples as lists, for JSON and argparse."""
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return value


_FIELD_CACHE: dict[type[Params], tuple[ParamField, ...]] = {}


def param_fields(cls: type[Params]) -> tuple[ParamField, ...]:
    """The documented fields of a Params class, in declaration order."""
    cached = _FIELD_CACHE.get(cls)
    if cached is not None:
        return cached
    hints = typing.get_type_hints(cls)
    fields = []
    for item in dataclasses.fields(cls):
        spec = item.metadata.get(_SPEC)
        if not isinstance(spec, ParamSpec):
            raise TypeError(f"{cls.__name__}.{item.name} must be declared with param()")
        fields.append(
            ParamField(
                name=item.name,
                type=hints[item.name],
                spec=spec,
                default=None if item.default is MISSING else item.default,
                required=item.default is MISSING,
            )
        )
    result = tuple(fields)
    _FIELD_CACHE[cls] = result
    return result


def effective_path_kind(
    command: str,
    field: ParamField,
    values: Mapping[str, Any] | object | None = None,
) -> PathKind | None:
    """Return the effective path kind for ``field`` given ``values`` (Params,
    Namespace, or Mapping).

    Handles mode-dependent fields such as ``reads convert``'s ``r1``/``r2``,
    which are input FASTQ files when ``to == 'ubam'`` and output filenames when
    ``to == 'fastq'``.
    """
    if field.spec.path is not None:
        return field.spec.path
    if command in {"reads convert", "reads/convert"} and field.name in {"r1", "r2"}:
        to = (
            values.get("to")
            if isinstance(values, Mapping)
            else getattr(values, "to", None)
            if values is not None
            else None
        )
        if to == "ubam":
            return "file"
    return None


def output_directory_inputs(cls: type[Params], values: Mapping[str, Any]) -> list[Any]:
    """Input path values that determine a command's default output folder."""
    from wgsextract_cli.core.output_location import BESIDE_INPUT_COMMANDS

    if (custom := cls.output_directory_inputs(values)) is not None:
        return custom
    if (
        cls.COMMAND in BESIDE_INPUT_COMMANDS
        or cls.SAVES_IN_WORKING_FOLDER
        or (cls.COMMAND == "workflow run" and values.get("batch"))
    ):
        return []
    return [
        values.get(item.name)
        for item in param_fields(cls)
        if item.name
        in {"input", "inputs", "r1", "r2", "vcf_input", "vcf_inputs", "proband"}
        and item.spec.path
        and not item.spec.writes
        and not (
            cls.COMMAND == "vcf trio"
            and bool(values.get("proband"))
            and item.name in {"input", "vcf_input"}
        )
        and not (
            item.name == "input"
            and cls.VCF_INPUT_OVERRIDES_INPUT
            and bool(values.get("vcf_input"))
        )
    ]


def output_directory_default(
    cls: type[Params], values: Mapping[str, Any]
) -> str | None:
    """Resolve outputs from a command's contract without constructing it.

    CLI modes can accept stdin or select a sub-operation before its required
    API fields exist, so output inference must not validate those fields.
    """
    from wgsextract_cli.core.config import output_directory

    if cls.COMMAND == "inspect":
        from wgsextract_cli.core import execution_context
        from wgsextract_cli.core.input_kinds import detect_input_kind

        raw_input = values.get("input")
        kind = detect_input_kind(raw_input) if raw_input else None
        if kind in ("fastq", "vcf"):
            return None
        if kind == "cfasta" and (
            (not values.get("detailed", False) and not values.get("verify_md5", False))
            or values.get("html") is False
        ):
            return None
        if execution_context.current().read_only or (
            values.get("cache") is False
            and not values.get("detailed", False)
            and not values.get("table_format")
            and not values.get("verify_md5", False)
        ):
            return None
    return output_directory(output_directory_inputs(cls, values))


def with_config_defaults(
    params: P,
    keep: Collection[str] = (),
    *,
    only: Collection[str] | None = None,
) -> P:
    """Fill ``None`` fields that have a ``config_key`` from config.toml, except
    the fields named in ``keep``. ``only`` limits which defaults are filled."""
    from wgsextract_cli.core.config import setting_or_default

    updates: dict[str, Any] = {}
    fields = param_fields(type(params))
    skipped = (
        set(keep)
        | set(params.ignored_config_defaults())
        | set(params.ignored_config_fields())
    )
    for item in fields:
        key = item.spec.config_key
        if (
            not key
            or item.name in skipped
            or (only is not None and item.name not in only)
            or getattr(params, item.name) is not None
        ):
            continue
        value = (
            output_directory_default(
                type(params), {f.name: getattr(params, f.name) for f in fields}
            )
            if key == "output_directory"
            else setting_or_default(key)
        )
        if value is not None and item.spec.cli_type is not None:
            try:
                value = item.spec.cli_type(str(value))
            except (ValueError, argparse.ArgumentTypeError) as e:
                logging.warning(f"Ignoring invalid config {key}: {e}")
                value = None
        if value is not None:
            updates[item.name] = value
    if not updates:
        return params
    configured = dataclasses.replace(params, **updates)
    object.__setattr__(
        configured,
        "_config_default_fields",
        params._config_default_fields.union(updates),
    )
    return configured


def from_namespace(cls: type[P], args: argparse.Namespace | Any) -> P:
    """Build ``cls`` from parsed CLI arguments.

    Missing attributes take the field default, so the partial namespaces older
    callers build keep working. A required field without a value raises the
    field's ``required_message`` as a usage error.
    """
    explicit = getattr(args, "_explicit_dests", None)
    if explicit is not None:
        cls.prepare_cli_args(args, explicit)
    values: dict[str, Any] = {}
    for item in param_fields(cls):
        value = getattr(args, item.dest, None)
        if value is None:
            if item.required:
                raise UsageError(
                    item.spec.required_message or f"{item.flags[0]} required."
                )
            continue
        if isinstance(value, list):
            value = tuple(value)
        values[item.name] = value
    params = cls(**values)
    if explicit is not None:
        object.__setattr__(
            params,
            "_config_default_fields",
            frozenset(
                item.name
                for item in param_fields(cls)
                if item.name in values
                and item.spec.config_key
                and item.dest not in explicit
            ),
        )
    return params


def job_values(params: Params, job: type) -> dict[str, Any]:
    """The values of ``params``' fields that the dataclass ``job`` also has,
    with paths as strings, to build a command's typed job."""
    names = {item.name for item in dataclasses.fields(job)}
    return {
        item.name: _strings(getattr(params, item.name))
        for item in param_fields(type(params))
        if item.name in names
    }


def _strings(value: Any) -> Any:
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if isinstance(value, tuple):
        return tuple(_strings(v) for v in value)
    return value


def json_schema(
    cls: type[Params], *, include_certification: bool = True
) -> dict[str, Any]:
    """A JSON Schema (draft 2020-12) of the parameters, for server mode and docs."""
    from wgsextract_cli.commands._certification import command_certification

    properties: dict[str, Any] = {}
    required: list[str] = []
    for item in param_fields(cls):
        property_schema = _type_schema(item.type, item.spec)
        if item.spec.description:
            property_schema["description"] = item.spec.description
        if item.required:
            required.append(item.name)
        else:
            default = item.default
            property_schema["default"] = _plain(default)
        properties[item.name] = property_schema
    schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": cls.__name__,
        "description": inspect.cleandoc(cls.__doc__ or "").split("\n\n")[0],
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
    if include_certification and (path := cls.certification_path()):
        certification = command_certification(path)
        schema["x-certification"] = certification.level.value
        schema["x-certification-evidence"] = certification.evidence()
    return schema


def _type_schema(tp: Any, spec: ParamSpec) -> dict[str, Any]:
    args = typing.get_args(tp) if _is_union(tp) else (tp,)
    nullable = type(None) in args
    base = next((a for a in args if a is not type(None)), str)
    schema: dict[str, Any]
    if typing.get_origin(base) is tuple:
        element = next((a for a in typing.get_args(base) if a is not Ellipsis), str)
        item = {"type": "string", "format": "path"} if spec.path else {"type": "string"}
        if element in (int, float):
            item = {"type": "integer" if element is int else "number"}
        schema = {"type": "array", "items": item}
        if (length := fixed_length(base)) is not None:
            schema.update(minItems=length, maxItems=length)
    elif spec.path or base is Path:
        schema = {"type": "string", "format": "path"}
    elif base is bool:
        schema = {"type": "boolean"}
    elif base is int:
        schema = {"type": "integer"}
    elif base is float:
        schema = {"type": "number"}
    else:
        schema = {"type": "string"}
    if spec.choices is not None:
        target = schema["items"] if schema["type"] == "array" else schema
        target["enum"] = list(spec.choices)
    if spec.minimum is not None:
        target = schema["items"] if schema["type"] == "array" else schema
        target["minimum"] = spec.minimum
    if nullable:
        schema["type"] = [schema["type"], "null"]
        if "enum" in schema:
            schema["enum"].append(None)
    return schema


def plain_help(text: str | None) -> str:
    """Help strings are argparse %-templates; render ``%%`` outside argparse."""
    return (text or "").replace("%%", "%")


def type_name(tp: Any) -> str:
    """A readable annotation: ``Path | None``, ``tuple[str, ...]``."""
    if _is_union(tp):
        return " | ".join(type_name(a) for a in typing.get_args(tp))
    if tp is type(None):
        return "None"
    if typing.get_origin(tp) is tuple:
        return "tuple[" + ", ".join(type_name(a) for a in typing.get_args(tp)) + "]"
    if typing.get_origin(tp) is typing.Literal:
        return "Literal[" + ", ".join(repr(a) for a in typing.get_args(tp)) + "]"
    if tp is Ellipsis:
        return "..."
    return str(getattr(tp, "__name__", tp))
