"""Running one operation: the result it records into, progress and cancellation."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Callable, Collection, Iterator, Sequence
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

from wgsextract_cli.core import execution_context
from wgsextract_cli.core._context_state import ConfigState
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.operation_signals import (
    EXIT_CANCELLED as EXIT_CANCELLED,
)
from wgsextract_cli.core.operation_signals import (
    Cancelled as Cancelled,
)
from wgsextract_cli.core.operation_signals import (
    CancelToken as CancelToken,
)
from wgsextract_cli.core.operation_signals import (
    ProgressCallback as ProgressCallback,
)
from wgsextract_cli.core.operation_signals import (
    ProgressEvent as ProgressEvent,
)
from wgsextract_cli.core.operation_signals import (
    cancel_event as cancel_event,
)
from wgsextract_cli.core.operation_signals import (
    checkpoint as checkpoint,
)
from wgsextract_cli.core.operation_signals import (
    report as report,
)
from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs
from wgsextract_cli.core.remote_input import check_public, is_url
from wgsextract_cli.core.results import (
    CommandResult,
    fail_from_exception,
    redact_params,
)

from ._command_kinds import (
    CLI_READ_ONLY_COMMANDS as CLI_READ_ONLY_COMMANDS,
)
from ._command_kinds import (
    READ_ONLY_COMMANDS as READ_ONLY_COMMANDS,
)
from ._command_kinds import (
    is_cli_read_only as is_cli_read_only,
)
from ._params import Params, param_fields, with_config_defaults

P = TypeVar("P", bound=Params)


class CommandFailed(Exception):
    """An operation failed; ``result`` holds the error, warnings and partial outputs."""

    def __init__(self, result: CommandResult) -> None:
        self.result = result
        error = result.error
        super().__init__(error.message if error else f"exit code {result.exit_code}")

    @property
    def exit_code(self) -> int:
        return self.result.exit_code


# Serializes the operations that write files or run long, and config changes.
_LOCK = threading.RLock()

_NO_ALIGNMENT_PREFLIGHT = {
    *CLI_READ_ONLY_COMMANDS,
    "library",
    "tools",
    "ref",
    "dev",
    "sign",
    "report",
    "fastq",
}

_NO_ALIGNMENT_PREFLIGHT_SUBCOMMANDS = frozenset(
    {
        ("reads", "archive"),
        ("reads", "restore"),
        ("reads", "split"),
    }
)

# Arguments that name a command's primary input files, and their manifest role.
INPUT_ARGS = {
    "input": "input",
    "vcf_input": "vcf_input",
    "proband": "proband",
    "r1": "fastq_r1",
    "r2": "fastq_r2",
}

_reference_input_checker: ContextVar[Callable[[Params], None] | None] = ContextVar(
    "reference_input_checker", default=None
)


@contextlib.contextmanager
def bind_reference_input_checker(
    checker: Callable[[Params], None] | None,
) -> Iterator[None]:
    """Bind the CLI online-only reference checker without api importing cli."""
    token = _reference_input_checker.set(checker)
    try:
        yield
    finally:
        _reference_input_checker.reset(token)


def checks_alignment_input(path: str) -> bool:
    """Whether the command at ``path`` (e.g. 'call small') runs ``samtools
    quickcheck`` on a BAM/CRAM ``--input`` before its handler starts."""
    words = tuple(path.split())
    exempt = not words or words[0] in _NO_ALIGNMENT_PREFLIGHT
    return not exempt and words not in _NO_ALIGNMENT_PREFLIGHT_SUBCOMMANDS


def reports_status(args: object) -> bool:
    """Whether a ``--status`` run only reports on existing outputs: it neither
    reads its input nor makes its output folder."""
    return bool(getattr(args, "status", False))


def input_role(command: str, dest: str) -> str:
    if command == "reads restore" and dest == "input":
        return "fastq_archive"
    return INPUT_ARGS[dest]


def command_reads_urls(command: str) -> bool:
    """Whether the command's ``--input`` may be an http(s) URL."""
    return command == "reads realign"


def card_wanted(command: str, requested: bool | None) -> bool:
    """Whether a run of ``command`` writes a result card: as ``requested``
    (--card/--no-card), else as config.toml's result_card. Help and settings
    commands never do, so a config that asks for cards doesn't litter the
    output folder with one per `config` run."""
    if is_cli_read_only(command):
        return False
    if requested is None:
        from wgsextract_cli.core.config import settings

        return bool(settings.get("result_card", False))
    return requested


def record_in_library(result: CommandResult) -> None:
    """Catalogue the run's outputs, and what it measured, in the My Genomes
    entry its input belongs to."""
    if result.status != "ok" or not result.command or is_cli_read_only(result.command):
        return
    from wgsextract_cli.core.mygenomes.outputs import record_result

    record_result(result)


def workspace_scope(
    target: object, *, private: bool = False, command: str = ""
) -> contextlib.AbstractContextManager[None]:
    """Enter the active sample workspace for ``target`` (CLI Namespace or Params)."""
    if private:
        return contextlib.nullcontext()
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE, active_workspace

    files = tuple(
        value
        for dest in INPUT_ARGS
        if not (
            command == "reads convert"
            and getattr(target, "to", None) == "fastq"
            and dest in {"r1", "r2"}
        )
        if (value := getattr(target, dest, None))
        and not (isinstance(value, str) and is_url(value))
    )
    folder = getattr(target, "genome_dir", None)
    if folder is None and files and not is_cli_read_only(command):
        from wgsextract_cli.core.mygenomes.catalog import library_root
        from wgsextract_cli.core.mygenomes.outputs import owning_entry
        from wgsextract_cli.core.output_location import primary_input

        primary = primary_input(files)
        root = library_root()
        if primary is not None and read_scope.may_follow(root):
            try:
                entry = owning_entry(primary, root=root)
            except Exception as exc:  # noqa: BLE001 - best-effort workspace lookup
                logging.debug(
                    "Skipping My Genomes workspace lookup for %s: %s", primary, exc
                )
                entry = None
            if (
                entry is not None
                and read_scope.may_follow(entry.folder)
                and read_scope.may_follow(entry.folder / WORKSPACE_FILE)
            ):
                folder = entry.folder
    elif folder is not None and not (
        read_scope.may_follow(folder)
        and read_scope.may_follow(Path(folder) / WORKSPACE_FILE)
    ):
        folder = None
    return active_workspace(folder, files)


def _alignment_suffix(input_path: str | Path) -> str:
    if isinstance(input_path, str) and is_url(input_path):
        return Path(urlsplit(input_path).path).suffix.lower()
    return Path(input_path).suffix.lower()


def validate_alignment_preflight(
    command: str,
    input_path: str | Path | None,
    *,
    status: bool = False,
    dry_run: bool = False,
) -> None:
    """Validate local or remote BAM/CRAM alignment input before running ``command``."""
    if not input_path or status or not checks_alignment_input(command):
        return
    remote = is_url(input_path)
    if remote and command_reads_urls(command) and dry_run:
        return
    if _alignment_suffix(input_path) not in {".bam", ".cram"}:
        return
    from wgsextract_cli.core.alignment.input import validate_alignment_input

    if remote:
        validate_alignment_input(input_path, allow_remote=command_reads_urls(command))
    else:
        validate_alignment_input(Path(input_path).expanduser())


def _runs_concurrently(params: Params) -> bool:
    """Whether a library call with ``params`` runs beside others rather than
    one at a time: a read-only command whose ``writes`` fields save nothing,
    except the ``ATOMIC_WRITES`` ones, whose saves may race."""
    return params.COMMAND in READ_ONLY_COMMANDS and not any(
        item.spec.writes
        and item.name not in params.ATOMIC_WRITES
        and getattr(params, item.name) not in (None, item.safe_value)
        for item in param_fields(type(params))
    )


def _before_tool(command: Sequence[str]) -> None:
    checkpoint()
    if command:
        name = Path(command[0]).name
        report("tool", f"Running {name}.", step=f"tool:{name}")
        checkpoint()  # the callback may have cancelled


def run_inline(
    params: P,
    impl: Callable[[P], None],
    explicit: Collection[str] = (),
    *,
    preflight: bool = True,
) -> None:
    """Run ``impl`` inside the caller's active result (the CLI's dispatch).

    ``explicit`` names fields the user set, which config must not override even
    when their value is None (``--threads auto``)."""
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.output_location import remove_if_empty

    filled = with_config_defaults(params, keep=explicit)
    if preflight and not reports_status(filled):
        filled.preflight()
    outdir = getattr(filled, "outdir", None)
    # The command creates its default output folder; a run that leaves it
    # empty (it failed, or wrote nothing) doesn't leave an empty WGSEv6/ behind.
    # A folder the user named stays, even empty.
    default = getattr(params, "outdir", None) is None and not settings.get(
        "output_directory"
    )
    fresh = (
        Path(outdir).expanduser()
        if default and outdir and not Path(outdir).expanduser().exists()
        else None
    )
    try:
        with (
            network_options(filled.network, filled.allow_large_download),
            execution_context.bound(allow_downloads=_allows_downloads(filled)),
        ):
            if execution_context.current().cli_run:
                checker = _reference_input_checker.get()
                if checker is not None:
                    checker(filled)
                else:
                    from wgsextract_cli.api._online_only import check_reference_inputs

                    check_reference_inputs(filled)
            impl(filled)
    finally:
        remove_if_empty(fresh)


def _allows_downloads(params: Params) -> bool:
    return (
        params.COMMAND
        in {
            "data get",
            "ref get",
            "tools get",
            "library examples get",
        }
        or (
            params.COMMAND == "dev benchmark"
            and getattr(params, "dataset", "fake") in {"real", "real-1x", "real-30x"}
        )
        or bool(getattr(params, "download", False))
    )


def use_config(
    path: str | os.PathLike[str] | None = None,
    *,
    workspace_dir: str | os.PathLike[str] | None = None,
) -> None:
    """Read settings for later calls from ``path``, or from default layered
    discovery when None (optionally anchored at ``workspace_dir``). Raises
    ``WGSExtractError`` for an invalid file.

    This sets the process's configuration, even when called inside a
    ``scoped_config`` block or a progress callback; ``scoped_config`` gives one
    thread's calls their own."""
    from wgsextract_cli.core.config import select_process_config

    with _LOCK:
        select_process_config(path, workspace_dir=workspace_dir)


@contextlib.contextmanager
def scoped_config(
    path: str | os.PathLike[str] | None = None,
    *,
    workspace_dir: str | os.PathLike[str] | None = None,
) -> Iterator[None]:
    """Run the calls made in the block, and the worker threads they start,
    with settings read from ``path`` (default layered discovery when None,
    optionally anchored at ``workspace_dir``), while other threads keep theirs.
    Raises ``WGSExtractError`` for an invalid file."""
    from wgsextract_cli.core.config import scoped_config as config_scope

    with config_scope(path, workspace_dir=workspace_dir):
        yield


def execute(
    params: P,
    impl: Callable[[P], None],
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
    write_manifest: bool = True,
    _publish_result: Callable[[CommandResult, Path | None], None] | None = None,
) -> CommandResult:
    """Run one operation as a library call and return its result.

    The human-readable report is not printed but kept in ``Result.text``, and
    external tools' stdout goes to stderr; the process's stdout is not
    redirected, so the caller's own writes (from a progress callback or other
    threads) still reach it. With ``check`` a failed or cancelled operation
    raises ``CommandFailed`` carrying the result; without it the
    result is returned with ``status`` and ``error`` set. The manifest is
    written next to the outputs as the CLI does, unless ``write_manifest`` is
    false. ``KeyboardInterrupt`` propagates, after the operation's tools are
    stopped. config.toml is loaded on the first call unless the host already
    loaded or selected one (see ``use_config``).
    """
    from wgsextract_cli.core.atomic_output import output_publication_scope
    from wgsextract_cli.core.command_migration import refuse_newer_data
    from wgsextract_cli.core.workspace_activity import workspace_use

    read_only = _runs_concurrently(params)
    read_only_invocation = execution_context.current().read_only
    with (
        contextlib.nullcontext() if read_only else _LOCK,
        workspace_use(),
        output_publication_scope(),
    ):
        # Library callers and the server's job workers don't go through main().
        refuse_newer_data()
        result, error, created, card, config = _run(
            params,
            impl,
            progress,
            cancel,
            read_only,
            card=write_manifest and not read_only_invocation,
        )
        if write_manifest and not read_only_invocation:
            from wgsextract_cli.core.result_card import publish

            if _publish_result is not None:
                try:
                    # _run has restored the caller's context; publication still
                    # belongs to this call and must observe its cancel token.
                    with execution_context.bound(cancel=cancel):
                        _publish_result(result, card)
                except Cancelled as e:
                    error = e
                    logging.error("Cancelled.")
                    result.fail("cancelled", "Cancelled.", EXIT_CANCELLED)
                except Exception as e:
                    error = e
                    fail_from_exception(result, e)
            else:
                try:
                    publish(result, card)
                except OSError as e:
                    logging.warning(f"Could not write the result manifest: {e}")
        from wgsextract_cli.core.output_location import remove_if_empty

        remove_if_empty(created)
        if not read_only_invocation:
            with execution_context.bound(config=config):
                record_in_library(result)
    if check and result.exit_code:
        raise CommandFailed(result) from error
    return result


def _card_path(
    params: Params, result: CommandResult, requested: bool | None
) -> Path | None:
    """Where the run's result card goes when the caller (``wgsextract serve
    --card``) or config.toml asks for one, as the CLI does. ``params`` are the
    ones the run used, with config defaults filled in."""
    from wgsextract_cli.core.result_card import NO_CARD, card_path

    if not card_wanted(params.COMMAND, requested):
        return None
    path = card_path(result, getattr(params, "outdir", None))
    if path is None:
        logging.info(NO_CARD)
    return path


def _run(
    params: P,
    impl: Callable[[P], None],
    progress: ProgressCallback | None,
    cancel: CancelToken | None,
    read_only: bool,
    *,
    card: bool = False,
) -> tuple[
    CommandResult, BaseException | None, Path | None, Path | None, ConfigState | None
]:
    """Run ``impl`` in a context of its own; the result, what failed it, and
    the default output folder it created (to remove if the run left it empty)
    and, with ``card``, where its result card goes."""
    from wgsextract_cli.api._platform_support import verify_platform_support
    from wgsextract_cli.commands._certification import record_certification
    from wgsextract_cli.core.accession_scope import accession_scope
    from wgsextract_cli.core.atomic_output import atomic_output_mode
    from wgsextract_cli.core.config import (
        ensure_settings_loaded,
        settings,
        snapshot_config,
    )
    from wgsextract_cli.core.process_registry import proc_registry
    from wgsextract_cli.core.ref_library.lookup import local_reference_lookup
    from wgsextract_cli.core.sample_workspace import recording_paused
    from wgsextract_cli.core.temp_directory import run_temporary_directory

    # A read-only call, running beside others, reads the configuration as it
    # was when it started, unaffected by a later use_config.
    config: ConfigState | None
    if read_only:
        config = snapshot_config()
    else:
        ensure_settings_loaded()
        config = execution_context.current().config
    scope = object()  # this call's tools, for cancel
    result = CommandResult(command=params.COMMAND)
    error: BaseException | None = None
    pause_recording = (
        recording_paused()
        if execution_context.current().read_only
        else contextlib.nullcontext()
    )
    with (
        execution_context.bound(
            result=result,
            json_mode=True,
            progress=progress,
            cancel=cancel,
            child_stdout_to_stderr=True,
            tool_hook=_before_tool,
            config=config,
            process_scope=scope,
        ),
        pause_recording,
        local_reference_lookup(),
        network_options(params.network, params.allow_large_download),
    ):
        record_certification(
            result,
            params.certification_path(),
            species=getattr(params, "species", None),
            dense_sa=bool(getattr(params, "dense_sa", False)),
        )
        default_outdir = getattr(params, "outdir", None) is None and not settings.get(
            "output_directory"
        )
        unregister = (
            cancel.on_cancel(lambda: proc_registry.cancel(scope)) if cancel else None
        )
        created = None
        try:
            params = _one_vcf_input(with_config_defaults(params))
            if not params.PRIVATE_PROVENANCE:
                result.provenance.params = redact_params(params.to_dict())
            checkpoint()
            report("start", params.COMMAND, 0.0)
            verify_platform_support(params)
            with workspace_scope(
                params, private=params.PRIVATE_PROVENANCE, command=params.COMMAND
            ):
                created = _prepare(params, result)
                with (
                    atomic_output_mode(bool(settings.get("atomic_outputs", False))),
                    run_temporary_directory(
                        None, fallback=getattr(params, "outdir", None)
                    ),
                    execution_context.bound(
                        allow_downloads=_allows_downloads(params),
                        compression_threads=getattr(params, "threads", None),
                    ),
                    _conversion_scope(params, result),
                    accession_scope(vars(params)),
                ):
                    impl(params)
            checkpoint()
            report("finish", params.COMMAND, 1.0)
        except KeyboardInterrupt:
            proc_registry.cleanup(scope)
            raise
        except (Exception, SystemExit) as e:
            error = e
            if cancel is not None and cancel.cancelled:
                logging.error("Cancelled.")
                result.fail("cancelled", "Cancelled.", EXIT_CANCELLED)
            else:
                fail_from_exception(result, e)
        finally:
            if unregister is not None:
                unregister()
            proc_registry.accept_new(scope)
    result.finalize(probe_tools=True)
    card_path = None
    if card:
        # The caller's request; the config the run read (a read-only call's snapshot).
        requested = execution_context.current().result_card
        with execution_context.bound(config=config):
            card_path = _card_path(params, result, requested)
    return result, error, created if default_outdir else None, card_path, config


def _conversion_scope(
    params: Params, result: CommandResult
) -> contextlib.AbstractContextManager[None]:
    if execution_context.current().server_job:
        from wgsextract_cli.core.conversion_evidence import (
            CONVERSION_OPS,
            capture_conversion,
        )

        if params.COMMAND.replace(" ", "/") in CONVERSION_OPS:
            return capture_conversion(params, result)
    return contextlib.nullcontext()


def _one_vcf_input(params: P) -> P:
    """Of ``input`` and ``vcf_input``, keep only the VCF an operation on one
    VCF reads (``vcf_input`` wins; ``proband`` overrides both), as
    ``resolve_vcf_input`` leaves the CLI's arguments, so the API records the
    same inputs and params."""
    if not params.VCF_INPUT_OVERRIDES_INPUT:
        return params
    unread: dict[str, Any] = {"input": None}
    if getattr(params, "proband", None) is not None:
        unread["vcf_input"] = None
    elif getattr(params, "vcf_input", None) is None:
        return params
    narrowed = replace(params, **unread)
    # replace() drops which fields config.toml filled; keep them.
    object.__setattr__(
        narrowed,
        "_config_default_fields",
        params._config_default_fields - unread.keys(),
    )
    return narrowed


def _prepare(params: Params, result: CommandResult) -> Path | None:
    """What dispatch does before a command: record and check the inputs, make
    the output folder."""
    if reports_status(params):
        return None
    params.preflight()
    input_path = getattr(params, "input", None)
    if (
        isinstance(input_path, str)
        and is_url(input_path)
        and command_reads_urls(params.COMMAND)
    ):
        check_public(input_path)  # Before a secret in it is recorded.
        result.add_input(
            input_path,
            "input",
            probe_remote=not getattr(params, "dry_run", False),
        )
    for name in () if params.PRIVATE_PROVENANCE else INPUT_ARGS:
        path = getattr(params, name, None)
        if isinstance(path, Path) and path.expanduser().exists():
            result.add_input(path.expanduser(), input_role(params.COMMAND, name))
    if not params.PRIVATE_PROVENANCE:
        from wgsextract_cli.core.config import output_directory as configured_outdir

        manifest_outdir = getattr(params, "outdir", None) or configured_outdir(
            [r.path for r in result.inputs]
        )
        if manifest_outdir:
            result.set_manifest_dir(manifest_outdir)
    validate_read_pair_inputs(
        params.COMMAND, getattr(params, "r1", None), getattr(params, "r2", None)
    )
    validate_alignment_preflight(
        params.COMMAND,
        None if params.PRIVATE_PROVENANCE else input_path,
        status=False,
        dry_run=bool(getattr(params, "dry_run", False)),
    )
    outdir = getattr(params, "outdir", None)
    if (
        not params.PRIVATE_PROVENANCE
        and not execution_context.current().read_only
        and isinstance(outdir, Path)
    ):
        from wgsextract_cli.core.output_location import make_output_folder

        return make_output_folder(outdir)
    return None
