# PEP 810 (Python 3.15+): defer heavy optional/post-parse modules until used.
__lazy_modules__ = [
    "wgsextract_cli.core.last_run",
    "wgsextract_cli.core.sample_workspace",
    "wgsextract_cli.cli.hints",
]

import argparse
import contextlib
import logging
import sys
from pathlib import Path

from wgsextract_cli.api._runtime import (
    INPUT_ARGS as INPUT_ARGS,
)
from wgsextract_cli.api._runtime import (
    CancelToken,
    bind_reference_input_checker,
    is_cli_read_only,
    validate_alignment_preflight,
    workspace_scope,
)
from wgsextract_cli.api._runtime import (
    card_wanted as card_wanted,
)
from wgsextract_cli.api._runtime import (
    checks_alignment_input as checks_alignment_input,
)
from wgsextract_cli.api._runtime import (
    command_reads_urls as _command_reads_urls,
)
from wgsextract_cli.api._runtime import (
    input_role as input_role,
)
from wgsextract_cli.api._runtime import (
    record_in_library as _record_in_library,
)
from wgsextract_cli.api._runtime import (
    reports_status as reports_status,
)
from wgsextract_cli.commands._certification import record_certification
from wgsextract_cli.commands._command_needs import (
    COMMAND_NEEDS,
    DOWNLOAD,
    HOURS,
    MINUTES,
)
from wgsextract_cli.commands._registry_metadata import DEPRECATED
from wgsextract_cli.core import execution_context, live_status, read_scope, stop
from wgsextract_cli.core.genome_library import apply_genome_selection
from wgsextract_cli.core.keep_awake import keep_awake
from wgsextract_cli.core.last_run import LogTail, record_last_run
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.output_location import remove_if_empty
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs
from wgsextract_cli.core.ref_library.lookup import local_reference_lookup
from wgsextract_cli.core.remote_input import check_public, is_url
from wgsextract_cli.core.results import (
    CommandResult,
    collecting,
    fail_from_exception,
    params_from_args,
    redact_argv,
    stdout_reserved,
    warn,
)
from wgsextract_cli.core.run_log import active_log_path
from wgsextract_cli.core.sample_workspace import SampleWorkspace

from . import online_only as cli_online_only
from ._style import deprecation_message
from .bootstrap import describe_signal, received_stop_signal
from .hints import print_next_steps
from .platform_support import verify_platform_support


class _SignalCancelToken(CancelToken):
    @property
    def cancelled(self) -> bool:
        return stop.requested() or super().cancelled


def dispatch_command(args: argparse.Namespace, explicit_dests: set[str]) -> None:
    """Run the parsed command and exit with its status code.

    Exit codes: 0 ok, 1 failure, 2 usage error, 3 missing dependency (and
    128+N when stopped by signal N). The command's result manifest is written
    next to its outputs; with --json it is also the only thing on stdout.
    On a terminal, a long run shows a progress line on stderr while it works
    and a successful run ends with 'Next:' hints there.
    """
    if not hasattr(args, "func"):
        raise RuntimeError("No command function is registered for parsed arguments.")

    working_directory: Path | None
    try:
        working_directory = Path.cwd()
    except OSError:
        working_directory = None
    as_json = bool(getattr(args, "json", False))
    result = CommandResult(
        command=getattr(args, "_command", None)
        or str(getattr(args, "command", None) or "wgsextract")
    )
    private = getattr(args, "_private_provenance", False)
    if not private:
        result.provenance.argv = redact_argv(
            getattr(args, "_argv", None) or sys.argv[1:]
        )
    result.run.join(
        getattr(args, "_parent_run", None),
        getattr(args, "_root_run", None),
        getattr(args, "_run_step", None),
    )
    if not private:
        result.provenance.params = params_from_args(args)
    if not as_json:
        result.stream_text(_to_stdout)
    reserved = stdout_reserved() if as_json else contextlib.nullcontext(sys.stdout)
    tail = LogTail()
    root = logging.getLogger()
    from wgsextract_cli.core.atomic_output import output_publication_scope

    context = execution_context.current()
    cancel = context.cancel or _SignalCancelToken()
    with (
        reserved as stdout,
        collecting(result, as_json=as_json),
        execution_context.bound(
            cancel=cancel,
            process_scope=context.process_scope or object(),
            cli_run=True,
            approved_online_only=context.approved_online_only
            if context.server_job
            else frozenset(
                execution_context.online_only_key(path)
                for path in getattr(args, "allow_online_only", ())
            ),
        ),
        network_options(
            getattr(args, "network", None), getattr(args, "allow_large_download", False)
        ),
        output_publication_scope(),
        read_scope.from_argument(getattr(args, "_read_scope", None)),
        bind_reference_input_checker(
            lambda params: cli_online_only.check_reference_inputs(params)
        ),
    ):
        root.addHandler(tail)
        try:
            with (
                _progress_line(args, result.command) as line,
                _rendering_progress(line),
                local_reference_lookup(),
            ):
                record_certification(
                    result,
                    result.command,
                    species=getattr(args, "species", None),
                    dense_sa=bool(getattr(args, "dense_sa", False)),
                )
                _run(args, explicit_dests, result)
        finally:
            root.removeHandler(tail)
        card = _card_path(args, result)
        has_manifest = result.manifest_path() is not None
        result.finalize(probe_tools=as_json or has_manifest)
        try:
            from wgsextract_cli.core.result_card import publish

            if has_manifest and (manifest := publish(result, card)):
                _index_output(args, manifest, result)
        except OSError as e:
            logging.warning(f"Could not write the result manifest: {e}")
        remove_if_empty(getattr(args, "_created_outdir", None))
        _record_in_library(result)
        record_last_run(
            result,
            log_tail=list(tail.lines),
            log_file=active_log_path(),
            working_directory=working_directory,
            private_provenance=private,
        )
        if result_file := getattr(args, "_result_file", None):
            try:
                Path(result_file).write_text(
                    result.to_json(), encoding="utf-8", newline="\n"
                )
            except OSError as e:
                logging.warning(f"Could not write the result to {result_file}: {e}")
        if as_json:
            stdout.write(result.to_json())
            stdout.flush()
    if result.exit_code:
        sys.exit(result.exit_code)
    print_next_steps(args, result)


def _to_stdout(text: str) -> None:
    print(text, end="")


def _card_path(args: argparse.Namespace, result: CommandResult) -> Path | None:
    """Where this run's card goes, or None when it gets none. A run with a
    card always writes its manifest too, for the full paths."""
    command = result.command or str(getattr(args, "command", None) or "")
    # A --status run only reports on existing outputs; it writes nothing.
    if reports_status(args) or not card_wanted(command, getattr(args, "card", None)):
        return None
    from wgsextract_cli.core.result_card import card_path

    path = card_path(result, getattr(args, "outdir", None))
    if path is None:
        from wgsextract_cli.core.result_card import NO_CARD

        logging.info(NO_CARD)
    return path


def _progress_line(
    args: argparse.Namespace, command: str
) -> contextlib.AbstractContextManager[object]:
    """The terminal's progress line, for long-running or download commands."""
    needs = COMMAND_NEEDS.get(command)
    if needs is None or needs.runtime not in (MINUTES, HOURS, DOWNLOAD):
        return contextlib.nullcontext()
    stream = sys.stderr
    as_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    if not live_status.wanted(stream, json=as_json, quiet=quiet):
        return contextlib.nullcontext()
    return live_status.LiveStatus(command, stream)


def _rendering_progress(line: object) -> contextlib.AbstractContextManager[object]:
    """Show the run's progress events (see api.ProgressEvent) on the line."""
    if not isinstance(line, live_status.LiveStatus):
        return contextlib.nullcontext()
    return execution_context.bound(progress=live_status.show_progress)


def _index_output(
    args: argparse.Namespace, manifest: Path, result: CommandResult
) -> None:
    """List a --genome run's manifest in the genome's sample workspace."""
    genome_dir = getattr(args, "genome_dir", None)
    if genome_dir and manifest.is_relative_to(Path(genome_dir).absolute()):
        SampleWorkspace(genome_dir).record_output(
            manifest, result.command, result.status
        )


def _run(
    args: argparse.Namespace, explicit_dests: set[str], result: CommandResult
) -> None:
    try:
        stop.checkpoint()
        if deprecation := DEPRECATED.get(result.command):
            warn(
                "deprecated_command",
                deprecation_message(deprecation),
                replacement=deprecation.replacement,
                remove_in=deprecation.remove_in,
            )
        verify_platform_support(args)
        private = getattr(args, "_private_provenance", False)
        if not private:
            apply_genome_selection(args, set(explicit_dests))
        if getattr(args, "_one_vcf_input", False):
            # Of --input and --vcf-input, only the VCF it reads is an input.
            from wgsextract_cli.core.vcf_input import resolve_vcf_input

            resolve_vcf_input(args)
        from wgsextract_cli.api._cli import command_params

        cls = command_params(
            str(getattr(args, "_command", None) or result.command or "")
        )
        if cls is not None:
            cls.prepare_cli_args(args, explicit_dests)
        _clear_ignored_config_defaults(args, explicit_dests, result.command)
        with workspace_scope(args, private=private, command=result.command):
            _run_command(args, explicit_dests, result)
        if getattr(args, "command", None) != "serve" and stop.requested():
            raise KeyboardInterrupt
    except (Exception, KeyboardInterrupt, SystemExit) as e:
        signum = received_stop_signal()
        error: BaseException = e
        if signum is not None:
            logging.info("Received %s, cleaning up...", describe_signal(signum))
            proc_registry.cleanup()
            error = SystemExit(128 + signum)
            if not isinstance(e, KeyboardInterrupt):
                logging.debug(
                    "Run was stopped by signal %d; replacing error raised during the stop",
                    signum,
                    exc_info=e,
                )
        fail_from_exception(result, error, debug=bool(getattr(args, "debug", False)))


def command_reads_urls(args: argparse.Namespace) -> bool:
    """Whether the command's --input may be an http(s) URL."""
    command = str(getattr(args, "_command", None) or "")
    if command:
        return _command_reads_urls(command)
    return (
        getattr(args, "command", None) == "reads"
        and getattr(args, "reads_cmd", None) == "realign"
    )


def _clear_ignored_config_defaults(
    args: argparse.Namespace, explicit_dests: set[str], command_name: str
) -> None:
    """Drop inherited config.toml defaults that do not apply to the selected mode."""
    from wgsextract_cli.api._cli import command_params
    from wgsextract_cli.api._params import Params, from_namespace, param_fields
    from wgsextract_cli.core.utils import UsageError

    command = str(getattr(args, "_command", None) or command_name or "")
    cls = command_params(command)
    if cls is None or cls.ignored_config_defaults is Params.ignored_config_defaults:
        return
    try:
        ignored = set(from_namespace(cls, args).ignored_config_defaults())
    except UsageError:
        return
    for item in param_fields(cls):
        if item.name in ignored and item.dest not in explicit_dests:
            setattr(args, item.dest, None)


def _run_command(
    args: argparse.Namespace, explicit_dests: set[str], result: CommandResult
) -> None:
    from wgsextract_cli.api._cli import command_params
    from wgsextract_cli.api._params import (
        Params,
        from_namespace,
        output_directory_default,
        param_fields,
        with_config_defaults,
    )

    command = str(getattr(args, "_command", None) or result.command or "")
    cls = command_params(command)
    if cls is not None:
        cls.prepare_cli_args(args, explicit_dests)
    # --genome fills in the input; preflight failures keep the snapshot.
    if (
        hasattr(args, "outdir")
        and args.outdir is None
        and "outdir" not in explicit_dests
    ):
        # Unset, outputs go to WGSEv6/ beside the lab's primary input, never in
        # its folder (core/output_location.py).
        from wgsextract_cli.core.config import output_directory, settings

        if cls is not None and any(item.name == "outdir" for item in param_fields(cls)):
            values = {
                item.name: value
                if (value := getattr(args, item.dest, None)) is not None
                else item.default
                for item in param_fields(cls)
            }
            args.outdir = output_directory_default(cls, values)
        else:
            args.outdir = output_directory([])
        args._default_outdir = args.outdir is not None and not settings.get(
            "output_directory"
        )
    private = getattr(args, "_private_provenance", False)
    offline_preview = result.command == "reads realign" and getattr(
        args, "dry_run", False
    )
    if not private:
        result.provenance.params = params_from_args(args)
    for dest in () if private else INPUT_ARGS:
        if (
            result.command == "reads convert"
            and getattr(args, "to", None) == "fastq"
            and dest in {"r1", "r2"}
        ):
            continue
        role = input_role(result.command, dest)
        value = getattr(args, dest, None)
        if isinstance(value, str) and value and Path(value).expanduser().exists():
            result.add_input(value, role)
        elif dest == "input" and is_url(value) and command_reads_urls(args):
            check_public(str(value))  # Before a secret in it is recorded.
            result.add_input(value, role, probe_remote=not offline_preview)
    if not private:
        from wgsextract_cli.core.config import output_directory as configured_outdir

        manifest_outdir = getattr(args, "outdir", None) or configured_outdir(
            [r.path for r in result.inputs]
        )
        if manifest_outdir:
            result.set_manifest_dir(manifest_outdir)
    status = reports_status(args)
    if not status and cls is not None and cls.preflight is not Params.preflight:
        explicit = {
            item.name for item in param_fields(cls) if item.dest in explicit_dests
        }
        with_config_defaults(from_namespace(cls, args), keep=explicit).preflight()
        args._preflight_done = True
    input_path = (
        getattr(args, "input", None)
        if (not private and "input" in explicit_dests)
        else None
    )
    if not status:
        validate_read_pair_inputs(
            result.command, getattr(args, "r1", None), getattr(args, "r2", None)
        )
    validate_alignment_preflight(
        result.command,
        input_path,
        status=status,
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    from wgsextract_cli.core.output_location import make_output_folder

    if (
        args.outdir
        and not status
        and not private
        and not is_cli_read_only(result.command)
    ):
        created = make_output_folder(args.outdir)
        if getattr(args, "_default_outdir", False):
            # Removed after the run, and its manifest, if left empty.
            args._created_outdir = created
    _run_handler(args)


def _run_handler(args: argparse.Namespace) -> None:
    from wgsextract_cli.core.accession_scope import accession_scope
    from wgsextract_cli.core.atomic_output import atomic_output_mode
    from wgsextract_cli.core.working_copies import working_copy_options

    read_only = is_cli_read_only(
        str(getattr(args, "_command", None) or getattr(args, "command", None) or "")
    )
    with (
        # The parser already applied config. Don't let --threads auto re-read it.
        execution_context.bound(
            compression_threads=getattr(args, "threads", None) or "auto"
        ),
        keep_awake(bool(getattr(args, "keep_awake", False)) and not read_only),
        working_copy_options(
            working_copies=getattr(args, "working_copies", None),
            working_copy_dir=getattr(args, "working_copy_dir", None),
            working_copy_max_size=getattr(args, "working_copy_max_size", None),
            working_copy_idle_hours=getattr(args, "working_copy_idle_hours", None),
        ),
        accession_scope(vars(args)),
    ):
        from wgsextract_cli.core.temp_directory import run_temporary_directory

        with atomic_output_mode(bool(getattr(args, "atomic_output", False))):
            if read_only:
                args.func(args)
            else:
                with run_temporary_directory(
                    getattr(args, "tmp_dir", None),
                    fallback=getattr(args, "outdir", None),
                ):
                    args.func(args)
