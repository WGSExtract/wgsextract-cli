"""Running one operation: the result it records into, progress and cancellation."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, TypeVar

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
from wgsextract_cli.core.remote_input import check_public, is_url
from wgsextract_cli.core.results import (
    CommandResult,
    fail_from_exception,
    redact_params,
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


# Quick reads that describe a sample, the reference library or the tools and
# change nothing, so library calls of them run concurrently unless a ``writes``
# field asks them to save files (see ``_runs_concurrently``); other operations
# run one at a time per process (see ``_LOCK``). The server offers these
# without --allow-jobs.
READ_ONLY_COMMANDS = frozenset(
    {
        "info",
        "info chip",
        "fastq info",
        "lookup",
        "sample show",
        "mygenomes list",
        "mygenomes show",
        "mygenomes scan",
        "ref status",
        "ref recheck",
        "ref library-list",
        "report-delta",
        "example-genome list",
        "deps check",
        "deps list",
    }
)

# Serializes the operations that write files or run long, and config changes.
_LOCK = threading.RLock()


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
    params: P, impl: Callable[[P], None], explicit: Collection[str] = ()
) -> None:
    """Run ``impl`` inside the caller's active result (the CLI's dispatch).

    ``explicit`` names fields the user set, which config must not override even
    when their value is None (``--threads auto``)."""
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.output_location import remove_if_empty

    filled = with_config_defaults(params, keep=explicit)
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
                from wgsextract_cli.cli.online_only import check_reference_inputs

                check_reference_inputs(filled)
            impl(filled)
    finally:
        remove_if_empty(fresh)


def _allows_downloads(params: Params) -> bool:
    return (
        params.COMMAND
        in {
            "ref aadr",
            "ref somalier",
            "ref imputation",
            "ref ancestry",
            "ref yleaf",
            "ref haplogrep",
            "ref gnomad-sv",
            "ref ybrowse",
            "ref download",
            "ref library",
            "ref test-genome",
            "ref gene-map",
            "ref clinvar",
            "ref dbsnp",
            "ref revel",
            "ref phylop",
            "ref gnomad",
            "ref spliceai",
            "ref alphamissense",
            "ref pharmgkb",
            "ref cadd",
            "ref gerp",
            "ref acmg-data",
            "ref bootstrap",
            "deps install",
            "vep download",
            "example-genome download",
        }
        or (
            params.COMMAND == "benchmark"
            and getattr(params, "dataset", "fake") in {"real", "real-1x", "real-30x"}
        )
        or bool(getattr(params, "download", False))
    )


def use_config(path: str | os.PathLike[str] | None = None) -> None:
    """Read settings for later calls from ``path``, or from the user's
    config.toml when None. Raises ``WGSExtractError`` for an invalid file.

    This sets the process's configuration, even when called inside a
    ``scoped_config`` block or a progress callback; ``scoped_config`` gives one
    thread's calls their own."""
    from wgsextract_cli.core.config import select_process_config

    with _LOCK:
        select_process_config(path)


@contextlib.contextmanager
def scoped_config(path: str | os.PathLike[str] | None = None) -> Iterator[None]:
    """Run the calls made in the block, and the worker threads they start,
    with settings read from ``path`` (the user's config.toml when None), while
    other threads keep theirs. Raises ``WGSExtractError`` for an invalid file."""
    from wgsextract_cli.core.config import scoped_config as config_scope

    with config_scope(path):
        yield


def execute(
    params: P,
    impl: Callable[[P], None],
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
    write_manifest: bool = True,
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

    read_only = _runs_concurrently(params)
    with (
        contextlib.nullcontext() if read_only else _LOCK,
        output_publication_scope(),
    ):
        result, error, created, card = _run(
            params, impl, progress, cancel, read_only, card=write_manifest
        )
        if write_manifest:
            from wgsextract_cli.core.result_card import publish

            try:
                publish(result, card)
            except OSError as e:
                logging.warning(f"Could not write the result manifest: {e}")
        from wgsextract_cli.core.output_location import remove_if_empty

        remove_if_empty(created)
    if check and result.exit_code:
        raise CommandFailed(result) from error
    return result


def _card_path(
    params: Params, result: CommandResult, requested: bool | None
) -> Path | None:
    """Where the run's result card goes when the caller (``wgsextract serve
    --card``) or config.toml asks for one, as the CLI does. ``params`` are the
    ones the run used, with config defaults filled in."""
    from wgsextract_cli.cli.dispatch import card_wanted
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
) -> tuple[CommandResult, BaseException | None, Path | None, Path | None]:
    """Run ``impl`` in a context of its own; the result, what failed it, and
    the default output folder it created (to remove if the run left it empty)
    and, with ``card``, where its result card goes."""
    from wgsextract_cli.commands._certification import record_certification
    from wgsextract_cli.core.atomic_output import atomic_output_mode
    from wgsextract_cli.core.config import (
        ensure_settings_loaded,
        settings,
        snapshot_config,
    )
    from wgsextract_cli.core.process_registry import proc_registry
    from wgsextract_cli.core.ref_library.lookup import local_reference_lookup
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
        local_reference_lookup(),
        network_options(params.network, params.allow_large_download),
    ):
        record_certification(result, params.certification_path())
        default_outdir = getattr(params, "outdir", None) is None and not settings.get(
            "output_directory"
        )
        params = _one_vcf_input(with_config_defaults(params))
        if not params.PRIVATE_PROVENANCE:
            result.provenance.params = redact_params(params.to_dict())
        unregister = (
            cancel.on_cancel(lambda: proc_registry.cancel(scope)) if cancel else None
        )
        created = None
        try:
            checkpoint()
            report("start", params.COMMAND, 0.0)
            created = _prepare(params, result)
            with (
                atomic_output_mode(bool(settings.get("atomic_outputs", False))),
                run_temporary_directory(None, fallback=getattr(params, "outdir", None)),
                execution_context.bound(
                    allow_downloads=_allows_downloads(params),
                    compression_threads=getattr(params, "threads", None),
                ),
                _conversion_scope(params, result),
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
    return result, error, created if default_outdir else None, card_path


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
    from wgsextract_cli.cli.dispatch import (
        INPUT_ARGS,
        checks_alignment_input,
        input_role,
        reports_status,
    )

    if reports_status(params):
        return None
    params.preflight()
    input_path = getattr(params, "input", None)
    if isinstance(input_path, str) and is_url(input_path):
        check_public(input_path)  # Before a secret in it is recorded.
        result.add_input(
            input_path,
            "input",
            probe_remote=not (
                params.COMMAND == "reads realign" and getattr(params, "dry_run", False)
            ),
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
    if isinstance(input_path, Path):
        input_path = input_path.expanduser()
        if input_path.suffix.lower() in {".bam", ".cram"} and checks_alignment_input(
            params.COMMAND
        ):
            from wgsextract_cli.core.alignment.input import validate_alignment_input

            validate_alignment_input(input_path)
    outdir = getattr(params, "outdir", None)
    if not params.PRIVATE_PROVENANCE and isinstance(outdir, Path):
        from wgsextract_cli.core.output_location import make_output_folder

        return make_output_folder(outdir)
    return None
