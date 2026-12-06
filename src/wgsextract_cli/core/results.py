"""Result manifests: the typed record of what one command read, wrote and found.

A command reaches the active ``CommandResult`` through ``current_result()`` and
records inputs, outputs, metrics, warnings and a ``details`` payload on it.
``cli.dispatch`` creates the result, maps exceptions to exit codes, writes
``<output>.manifest.json`` next to the outputs and, with ``--json``,
prints the same document to stdout. The model is plain dataclasses so library
callers (the typed API, server mode) can return it directly.

The document follows ``assets/schemas/wgsextract.result.1.schema.json``;
docs/result-manifest.md describes it. ``core.result_schema`` generates that
contract from these actual writer dataclasses and their annotated constraints;
``scripts/gen_output_schemas.py --check`` detects stale committed schemas.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import logging
import os
import platform as _platform
import re
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Final, Literal, TextIO, overload

from wgsextract_cli import __version__
from wgsextract_cli.core import execution_context
from wgsextract_cli.core.artifacts import (
    ArtifactRecord,
    Lifecycle,
    Lineage,
    Producer,
    RunRecord,
)
from wgsextract_cli.core.certification import CertificationLabel
from wgsextract_cli.core.docs_links import (
    DOCUMENTED_WARNINGS,
    diagnostic_url,
    with_doc_url,
)
from wgsextract_cli.core.errors import ERROR_CODES, ArtifactProblem, CodedError
from wgsextract_cli.core.output_schema import Constraints
from wgsextract_cli.core.provenance_records import (
    Fingerprint as Fingerprint,
)
from wgsextract_cli.core.provenance_records import (
    ReferenceRecord,
    ResourceRecord,
)
from wgsextract_cli.core.result_files import (
    FINGERPRINT_PREFIX as FINGERPRINT_PREFIX,
)
from wgsextract_cli.core.result_files import (
    FileRecord as FileRecord,
)
from wgsextract_cli.core.result_files import (
    _utc,
)
from wgsextract_cli.core.result_files import (
    file_kind as file_kind,
)
from wgsextract_cli.core.result_files import (
    fingerprint as fingerprint,
)
from wgsextract_cli.core.result_warnings import ResultWarning as ResultWarning
from wgsextract_cli.core.result_warnings import Scalar as Scalar
from wgsextract_cli.core.result_warnings import add_warning
from wgsextract_cli.core.tool_versions import tool_version, tools_in_command

SCHEMA_ID: Final = "wgsextract.result/1"
SCHEMA_RESOURCE = "assets/schemas/wgsextract.result.1.schema.json"
MANIFEST_SUFFIX = ".manifest.json"
MANIFESTS_DIR: Final = "manifests"

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_MISSING_DEPENDENCY = 3

Status = Literal["ok", "failed", "cancelled"]
ErrorKind = Literal["failure", "usage", "missing_dependency", "cancelled"]
_COMPRESSION_SUFFIXES = (".gz", ".bgz", ".zst", ".bz2", ".xz")
_SECRET_NAME = re.compile(r"token|secret|password|passwd|credential|api[_-]?key", re.I)


def manifest_dir_for(folder: str | os.PathLike[str]) -> Path:
    """The ``manifests/`` folder inside the output folder ``folder``. It nests
    even when ``folder`` is itself named ``manifests``: that is then a folder
    the user chose for outputs, and its manifests go in its own subfolder."""
    return Path(folder) / MANIFESTS_DIR


def manifest_base_dir(manifest: str | os.PathLike[str]) -> Path:
    """The output folder a manifest describes: its parent's parent when it
    lives in a ``manifests/`` subfolder, otherwise its parent."""
    parent = Path(manifest).parent
    return parent.parent if parent.name == MANIFESTS_DIR else parent


def manifest_path_for(
    output: str | os.PathLike[str],
    outdir: str | os.PathLike[str] | None = None,
) -> Path:
    """``<outdir>/manifests/<output>.manifest.json`` minus a compression suffix:
    ``out/s_MT.vcf.gz`` -> ``out/manifests/s_MT.vcf.manifest.json``. The type
    extension stays, so outputs differing only in type (``s_MT.fasta``) get
    their own manifest."""
    path = Path(output)
    name = path.name
    if path.suffix.lower() in _COMPRESSION_SUFFIXES:
        name = name[: -len(path.suffix)]
    base = Path(outdir) if outdir is not None else path.parent
    return manifest_dir_for(base) / (name + MANIFEST_SUFFIX)


@dataclass
class Provenance:
    version: Annotated[str, Constraints(description="wgsextract-cli version.")] = (
        __version__
    )
    argv: list[str] = field(default_factory=list)
    params: Annotated[
        dict[str, object],
        Constraints(
            description="Effective option values after config defaults; secrets redacted."
        ),
    ] = field(default_factory=dict)
    tools: Annotated[
        dict[str, str],
        Constraints(description="Version of each external tool the command ran."),
    ] = field(default_factory=dict)
    reference: ReferenceRecord | None = None
    platform: str = field(default_factory=_platform.platform)
    python: str = field(default_factory=_platform.python_version)
    started: Annotated[str, Constraints(format="date-time")] = field(
        default_factory=lambda: _utc(time.time())
    )
    finished: Annotated[str, Constraints(format="date-time")] = ""
    elapsed_s: Annotated[float, Constraints(minimum=0)] = 0.0


def _json_safe(value: object) -> object:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_json_safe(v) for v in value]
        return sorted(items, key=str) if isinstance(value, (set, frozenset)) else items
    return str(value)


@overload
def _redact_strings(value: str) -> str: ...


@overload
def _redact_strings(value: object) -> object: ...


def _redact_strings(value: object) -> object:
    """Strip URL credentials and query strings from every string in ``value``."""
    from wgsextract_cli.core.download_progress import redact_urls

    if isinstance(value, str):
        return redact_urls(value) if "://" in value else value
    if isinstance(value, dict):
        return {k: _redact_strings(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_strings(v) for v in value]
    return value


def params_from_args(args: argparse.Namespace) -> dict[str, object]:
    """The effective options of a run, minus internals and secrets."""
    return redact_params(
        {
            key: value
            for key, value in vars(args).items()
            if not key.startswith("_")
            and key not in {"func", "parent_pid"}
            and not callable(value)
        }
    )


def redact_params(values: Mapping[str, object]) -> dict[str, object]:
    """Parameters safe to record: secret ones and URL credentials and
    queries hidden."""
    return {
        key: "<redacted>"
        if _SECRET_NAME.search(key)
        else _redact_strings(_json_safe(value))
        for key, value in sorted(values.items())
    }


def redact_argv(argv: Sequence[str]) -> list[str]:
    """A command line safe to record: secret options and URL credentials hidden."""
    redacted: list[str] = []
    hide_next = False
    for arg in argv:
        if hide_next:
            redacted.append("<redacted>")
            hide_next = False
            continue
        name, eq, _value = arg.partition("=")
        secret = name.startswith("-") and bool(_SECRET_NAME.search(name))
        if secret and eq:
            redacted.append(f"{name}=<redacted>")
            continue
        hide_next = secret
        redacted.append(_redact_strings(arg))
    return redacted


@dataclass
class ResultError:
    kind: ErrorKind
    message: str
    code: Annotated[str, Constraints(pattern="^[a-z][a-z0-9_]*$")] | None = field(
        default=None, metadata={"omit_none": True}
    )
    doc_url: str | None = field(init=False, default=None, metadata={"omit_none": True})

    def __post_init__(self) -> None:
        if self.code in ERROR_CODES:
            self.doc_url = diagnostic_url(self.code)
        elif self.code is None and self.kind in ("usage", "missing_dependency"):
            self.doc_url = diagnostic_url(self.kind)


@dataclass
class CommandResult:
    """What one command read, wrote and found; serialised as wgsextract.result/1."""

    schema: Literal["wgsextract.result/1"] = field(init=False, default=SCHEMA_ID)
    command: Annotated[
        str,
        Constraints(description='The subcommand path, e.g. "vcf snp".', minLength=1),
    ]
    status: Status = "ok"
    exit_code: Annotated[
        int,
        Constraints(
            description="0 ok, 1 failure, 2 usage error, 3 missing dependency; 128+N after signal N.",
            minimum=0,
            maximum=255,
        ),
    ] = EXIT_OK
    error: ResultError | None = None
    inputs: list[FileRecord] = field(default_factory=list)
    outputs: list[FileRecord] = field(default_factory=list)
    metrics: Annotated[
        dict[str, Scalar],
        Constraints(
            description="Command-specific scalar metrics. Successful lineage y-haplogroup "
            "runs report integer counts at the called branch (terminal_derived_markers, "
            "terminal_ancestral_markers) and along its full lineage (path_derived_markers, "
            "path_ancestral_markers), plus Yleaf's qc1_score, qc2_score and qc3_score. "
            "Missing metrics in older documents are unknown. See docs/result-manifest.md "
            "for command-specific meanings."
        ),
    ] = field(default_factory=dict)
    warnings: list[ResultWarning] = field(default_factory=list)
    resources: list[ResourceRecord] = field(default_factory=list)
    details: Annotated[
        dict[str, object] | None,
        Constraints(description="Command-specific structured result, or null."),
    ] = None
    manifest: Annotated[
        str | None,
        Constraints(
            description="Absolute path of the manifest file written for this run, or null when none was written."
        ),
    ] = None
    provenance: Provenance = field(default_factory=Provenance)
    run: Annotated[
        RunRecord,
        Constraints(description="This run's identity in its workflow."),
    ] = field(default_factory=RunRecord)
    certification: CertificationLabel | None = field(
        default=None, metadata={"omit_none": True}
    )

    def __post_init__(self) -> None:
        self.failure_artifact: ArtifactProblem | None = None
        self._lock = threading.Lock()
        self._tools: set[str] = set()
        self._tool_versions: dict[str, str] = {}
        self._manifest_stem: Path | None = None
        self._manifest_dir: Path | None = None
        self._failed_attempt: Path | None = None
        self._clock = time.monotonic()
        self._text_lock = threading.RLock()
        self._text: list[str] = []
        self._text_sink: Callable[[str], object] | None = None
        self.lineage = Lineage()

    # --- recording -------------------------------------------------------

    def add_input(
        self,
        path: str | os.PathLike[str] | None,
        role: str = "input",
        *,
        probe_remote: bool = True,
    ) -> None:
        if not path:
            return
        record = FileRecord.describe(path, role, probe_remote=probe_remote)
        with self._lock:
            if not any(r.path == record.path and r.role == role for r in self.inputs):
                self.inputs.append(record)

    def add_output(
        self,
        path: str | os.PathLike[str] | None,
        role: str,
        *,
        kind: str | None = None,
        metrics: Mapping[str, Scalar] | None = None,
        lifecycle: Lifecycle | None = None,
        sources: Sequence[str | os.PathLike[str]] | None = None,
        artifact: ArtifactRecord | None = None,
        producer: Producer | None = None,
        omit_sample_names: bool = False,
        no_overwrite: bool = False,
    ) -> None:
        """Register an output; it is stat'ed and fingerprinted when finalised.

        A genomic output defaults to ``final`` with all genomic inputs as sources.
        Set ``lifecycle``, ``sources``, or ``artifact`` to override its lineage.
        ``producer`` identifies an earlier run; ``omit_sample_names`` hides sample names.
        Set ``no_overwrite`` only after publishing without replacing an existing file."""
        if not path:
            return
        absolute = str(Path(path).expanduser().absolute())
        with self._lock:
            self.lineage.declare(absolute, lifecycle, sources, artifact, producer)
            if omit_sample_names:
                self.lineage.omit_sample_names.add(absolute)
            for record in self.outputs:
                if record.path == absolute:
                    record.role = role
                    record.metrics.update(metrics or {})
                    return
            self.outputs.append(
                FileRecord(
                    path=absolute,
                    kind=kind or file_kind(absolute),
                    role=role,
                    metrics=dict(metrics or {}),
                )
            )
            inputs = [record.path for record in self.inputs]
        if no_overwrite:
            return
        from wgsextract_cli.core.output_location import primary_overwrite_warning

        notice = primary_overwrite_warning(
            absolute, inputs, self.provenance.params.get("outdir")
        )
        if notice:
            logging.warning(notice)
            self.warn("primary_overwrite", notice, path=absolute)

    def discard_output(self, path: str | os.PathLike[str]) -> None:
        """Before deleting a file this run made, keep it only as a discarded
        temporary file: attributable as a source, not listed as an output."""
        absolute = str(Path(path).expanduser().absolute())
        with self._lock:
            gone = [r for r in self.outputs if r.path == absolute]
            self.outputs[:] = [r for r in self.outputs if r.path != absolute]
        self.lineage.discard(gone, self.run, self.command)

    def add_metrics(self, **metrics: Scalar) -> None:
        with self._lock:
            self.metrics.update(metrics)

    def add_resource(self, record: ResourceRecord) -> None:
        """Record a public resource the run used (listed once)."""
        with self._lock:
            if record not in self.resources:
                self.resources.append(record)

    def warn(self, code: str, message: str, **details: Scalar) -> bool:
        """Record a structured warning without logging; return whether it was added."""
        warning = ResultWarning(code, _redact_strings(message), dict(details))
        with self._lock:
            return add_warning(self.warnings, warning)

    @property
    def text(self) -> str:
        """The human-readable report: what the CLI prints on stdout without
        --json, less external tools' own output. Not part of the manifest."""
        with self._text_lock:
            return "".join(self._text)

    def add_text(self, text: str) -> None:
        """Append to ``text``, passing it on to the sink set by ``stream_text``."""
        with self._text_lock:
            self._text.append(text)
            if self._text_sink is not None:
                self._text_sink(text)

    def stream_text(self, sink: Callable[[str], object] | None) -> None:
        """Pass ``text`` to ``sink`` as it is written (the CLI's stdout)."""
        with self._text_lock:
            self._text_sink = sink

    def set_details(self, details: Mapping[str, object] | None) -> None:
        self.details = None if details is None else dict(details)

    def set_reference(
        self, path: str | os.PathLike[str] | None, build: str | None = None
    ) -> None:
        if not path:
            return
        absolute = Path(path).expanduser().absolute()
        self.provenance.reference = ReferenceRecord(
            path=str(absolute),
            build=build,
            fingerprint=fingerprint(absolute) if absolute.is_file() else None,
        )

    def set_manifest_stem(self, stem: str | os.PathLike[str]) -> None:
        """Name the manifest ``<stem>.manifest.json`` inside ``manifests/`` instead of after an output."""
        self._manifest_stem = Path(stem).expanduser().absolute()

    def set_manifest_dir(self, outdir: str | os.PathLike[str] | None) -> None:
        """Output directory whose ``manifests/`` folder receives this run's manifest
        whenever an output (such as an index) lands in a source/lab folder."""
        self._manifest_dir = Path(outdir).expanduser().absolute() if outdir else None

    def _lab_input_folders(self) -> set[Path]:
        from wgsextract_cli.core.output_location import primary_rank

        return {
            Path(record.path).expanduser().absolute().parent
            for record in self.inputs
            if "://" not in record.path and primary_rank(record.path) is not None
        }

    def _resolve_manifest_dir(self, default_base: Path) -> Path:
        if self._manifest_dir is not None and default_base in self._lab_input_folders():
            return manifest_dir_for(self._manifest_dir)
        return manifest_dir_for(default_base)

    def manifest_path_for_output(self, output: str | os.PathLike[str]) -> Path:
        """Where this run publishes the manifest named after ``output``:
        :func:`manifest_path_for`, redirected to the output directory's
        ``manifests/`` when ``output`` sits in a lab input folder."""
        output = Path(output).expanduser().absolute()
        name = manifest_path_for(output).name
        return self._resolve_manifest_dir(output.parent) / name

    def expect_output(self, output: str | os.PathLike[str]) -> None:
        """The run will write ``output``. If it fails before registering any
        output, its manifest is ``<outdir>/manifests/<output>.failed.manifest.json``
        (named as :func:`manifest_path_for` does), so the failed attempt is on record
        without replacing an earlier run's manifest; the next manifest written
        under the output's own name removes it."""
        output = Path(output).expanduser().absolute()
        stem = manifest_path_for(output).name.removesuffix(MANIFEST_SUFFIX)
        self._failed_attempt = (
            self._resolve_manifest_dir(output.parent)
            / f"{stem}.failed{MANIFEST_SUFFIX}"
        )

    def record_tool_command(self, command: Sequence[str]) -> None:
        tools = tools_in_command(command)
        with self._lock:
            self._tools.update(tools)

    def record_tool_version(self, tool: str, version: str) -> None:
        """Record the version of the tool that ran, as when an override path
        isn't the installation a probe by name would find."""
        with self._lock:
            self._tools.add(tool)
            self._tool_versions[tool] = version

    def fail(
        self, kind: ErrorKind, message: str, exit_code: int, *, code: str | None = None
    ) -> None:
        self.status = "cancelled" if kind == "cancelled" else "failed"
        self.exit_code = exit_code
        self.error = ResultError(kind, _redact_strings(message), code)

    def manifest_path(self) -> Path | None:
        if self._manifest_stem is not None:
            stem = self._manifest_stem
            return self._resolve_manifest_dir(stem.parent) / (
                stem.name + MANIFEST_SUFFIX
            )
        for record in self.outputs:
            if record.kind != "directory":
                return self.manifest_path_for_output(record.path)
        for record in self.outputs:
            base = Path(record.path)
            return self._resolve_manifest_dir(base) / (base.name + MANIFEST_SUFFIX)
        return self._failed_attempt if self.status != "ok" else None

    def finalize(self, *, probe_tools: bool = True) -> None:
        """Stat the outputs and fill in timing and tool versions."""
        for record in self.outputs:
            record.refresh()
        if self.provenance.reference is None:
            ref = self.provenance.params.get("ref")
            if isinstance(ref, str) and Path(ref).expanduser().is_file():
                self.set_reference(ref)
        self.lineage.annotate(self)
        if probe_tools:
            self.provenance.tools = {
                tool: version
                for tool in sorted(self._tools)
                if (version := self._tool_versions.get(tool) or tool_version(tool))
            }
        self.provenance.finished = _utc(time.time())
        self.provenance.elapsed_s = round(time.monotonic() - self._clock, 3)

    def to_dict(self) -> dict[str, object]:
        document: dict[str, object] = {}
        for item in dataclasses.fields(self):
            value = getattr(self, item.name)
            if value is not None or not item.metadata.get("omit_none"):
                document[item.name] = _json_safe_dataclass(value)
        return document

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2) + "\n"

    def write_manifest(self) -> Path | None:
        """Write the manifest atomically in ``<outdir>/manifests/``; None if it has none."""
        from wgsextract_cli.core import read_scope
        from wgsextract_cli.core.atomic_output import atomic_output
        from wgsextract_cli.core.run_log import is_run_log_path

        path = self.manifest_path()
        if path is None:
            return None
        base = manifest_base_dir(path)
        if not base.is_dir():
            if (
                self._manifest_dir is not None
                and base == self._manifest_dir
                and bool(self.outputs)
                and read_scope.may_follow(path)
            ):
                base.mkdir(parents=True, exist_ok=True)
            else:
                return None
        if not read_scope.may_follow(path):
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        if is_run_log_path(path):
            raise FileExistsError(f"{path} is this run's log file; not replacing it.")
        previous, self.manifest = self.manifest, str(path)
        try:
            with atomic_output(path, retire_indexes=False) as staged:
                Path(staged).write_text(self.to_json(), encoding="utf-8", newline="\n")
        except BaseException:
            self.manifest = previous
            raise
        if self._failed_attempt is not None and path != self._failed_attempt:
            self._failed_attempt.unlink(missing_ok=True)
        return path


def fail_from_exception(
    result: CommandResult, error: BaseException, *, debug: bool = False
) -> None:
    """Log ``error`` and record it on ``result`` with its exit code.

    Exit codes: 2 usage error, 3 missing dependency (also when a wrapper
    re-raised one), 128+N when stopped by signal N, otherwise 1.
    """
    import signal

    from wgsextract_cli.core.utils import (
        MissingDependencyError,
        UsageError,
        WGSExtractError,
    )

    if isinstance(error, UsageError):
        result.fail("usage", str(error), EXIT_USAGE, code=getattr(error, "code", None))
        _log_error(result, str(error))
    elif isinstance(error, MissingDependencyError):
        result.fail("missing_dependency", str(error), EXIT_MISSING_DEPENDENCY)
        _log_error(result, str(error))
    elif isinstance(error, CodedError):
        result.fail("failure", str(error), EXIT_FAILURE, code=error.code)
        result.failure_artifact = error.artifact
        _log_error(result, str(error))
    elif isinstance(error, WGSExtractError):
        _fail_unexpected(result, error, str(error))
        _log_error(result, str(error))
    elif isinstance(error, KeyboardInterrupt):
        logging.error("Interrupted.")
        result.fail("cancelled", "Interrupted.", 128 + signal.SIGINT)
    elif isinstance(error, SystemExit):
        code = (
            error.code
            if isinstance(error.code, int)
            else (0 if error.code is None else 1)
        )
        if isinstance(error.code, str):
            logging.error(error.code)
        if code > 128:
            result.fail("cancelled", f"Stopped by signal {code - 128}.", code)
        elif code:
            message = (
                error.code
                if isinstance(error.code, str)
                else f"Exited with code {code}."
            )
            result.fail("usage" if code == EXIT_USAGE else "failure", message, code)
    else:
        message = f"An unexpected error occurred: {error}"
        _fail_unexpected(result, error, message)
        if debug:
            logging.error("An unexpected error occurred:", exc_info=error)
        else:
            _log_error(result, message)


def _log_error(result: CommandResult, message: str) -> None:
    logging.error(with_doc_url(message, result.error.doc_url if result.error else None))


def _fail_unexpected(result: CommandResult, error: BaseException, message: str) -> None:
    """Fail the run, keeping exit 3 when a wrapper re-raised a dependency error."""
    from wgsextract_cli.core.utils import MissingDependencyError

    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, MissingDependencyError):
            result.fail("missing_dependency", message, EXIT_MISSING_DEPENDENCY)
            return
        seen.add(id(cause))
        cause = cause.__cause__
    result.fail("failure", message, EXIT_FAILURE)


def _json_safe_dataclass(value: object) -> object:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            item.name: _json_safe_dataclass(field_value)
            for item in dataclasses.fields(value)
            if (field_value := getattr(value, item.name)) is not None
            or not item.metadata.get("omit_none")
        }
    if isinstance(value, list):
        return [_json_safe_dataclass(v) for v in value]
    return _json_safe(value)


def load_schema() -> dict[str, Any]:
    """The wgsextract.result/1 JSON Schema shipped with the package."""
    text = resources.files("wgsextract_cli").joinpath(SCHEMA_RESOURCE).read_text(encoding="utf-8")  # fmt: skip
    schema: dict[str, Any] = json.loads(text)
    return schema


# --- the active result -----------------------------------------------------

# The running command's result is on its ExecutionContext, which worker threads
# started through core.execution_context inherit; concurrent library calls on
# other threads each have their own.


def current_result() -> CommandResult:
    """The result of the running command; a throwaway one outside dispatch."""
    active = execution_context.current().result
    return active if active is not None else CommandResult(command="")


def json_mode() -> bool:
    return execution_context.current().json_mode


@contextlib.contextmanager
def collecting(result: CommandResult, *, as_json: bool = False) -> Iterator[None]:
    with execution_context.bound(result=result, json_mode=as_json):
        yield


def record_tool_command(command: Sequence[str]) -> None:
    active = execution_context.current().result
    if active is not None:
        active.record_tool_command(command)


def warn(code: str, message: str, **details: Scalar) -> None:
    """Log a warning and record it on the running command's result."""
    if current_result().warn(code, message, **details):
        url = diagnostic_url(code) if code in DOCUMENTED_WARNINGS else None
        logging.warning(with_doc_url(message, url))


def human_output(*values: object, sep: str = " ", end: str = "\n") -> None:
    """print() for human-readable results: the text goes on the running
    command's ``CommandResult.text``, which the CLI streams to stdout unless
    --json is given. Outside a command it is printed."""
    text = sep.join(map(str, values)) + end
    context = execution_context.current()
    if context.result is not None:
        context.result.add_text(text)
    elif not context.json_mode:
        print(text, end="")


FileSnapshot = dict[str, tuple[int, int]]


def file_snapshot(
    root: str | os.PathLike[str], *, prefix: str = "", recursive: bool = True
) -> FileSnapshot:
    """Size and mtime of every regular file under ``root`` whose name starts with
    ``prefix`` (manifests, lock files and hidden files excepted), for
    ``record_changed_files``."""
    snapshot: FileSnapshot = {}
    for directory, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if recursive and not d.startswith(".")]
        for name in files:
            if (
                not name.startswith(prefix)
                or name.startswith(".")
                or name.endswith((MANIFEST_SUFFIX, ".lock", ".guard"))
            ):
                continue
            path = os.path.join(directory, name)
            try:
                info = os.stat(path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                snapshot[os.path.abspath(path)] = (info.st_size, info.st_mtime_ns)
    return snapshot


def record_changed_files(
    root: str | os.PathLike[str],
    before: FileSnapshot,
    role: str,
    *,
    prefix: str = "",
    recursive: bool = True,
) -> list[str]:
    """Add every file ``file_snapshot`` finds new or changed since ``before`` as
    an output: for installers that don't report what they wrote."""
    after = file_snapshot(root, prefix=prefix, recursive=recursive)
    changed = sorted(path for path, state in after.items() if before.get(path) != state)
    for path in changed:
        current_result().add_output(path, role)
    return changed


@contextlib.contextmanager
def stdout_reserved() -> Iterator[TextIO]:
    """Send everything written to stdout, by Python or by child processes, to
    stderr; yield a stream that still reaches the real stdout.

    For the CLI's ``--json``, where stdout must carry only the manifest. Either
    stream may be None (pythonw, a windowed app); output for a missing stream is
    dropped."""
    out, err = sys.stdout, sys.stderr
    if out is None:
        with open(os.devnull, "w", encoding="utf-8", newline="\n") as sink:
            yield sink
        return
    out.flush()
    try:
        fd: int | None = out.fileno()
    except (AttributeError, OSError, ValueError):
        fd = None
    if fd is None:
        with contextlib.redirect_stdout(err):
            yield out
        return
    if err is not None:
        err.flush()
    saved = os.dup(fd)
    try:
        if err is not None:
            try:
                os.dup2(err.fileno(), fd)
            except (AttributeError, OSError, ValueError):
                err = None
        if err is None:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, fd)
            os.close(devnull)
        real = open(saved, "w", encoding="utf-8", newline="\n", closefd=False)  # noqa: SIM115
        try:
            yield real
        finally:
            real.flush()
            out.flush()
            os.dup2(saved, fd)
    finally:
        os.close(saved)
