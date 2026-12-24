#!/usr/bin/env python3

import os
import sys
from collections.abc import Sequence
from contextlib import ExitStack

from .cli.argv import config_path_from_argv, show_version, version_only
from .cli.stdio import configure_stdio_encoding
from .core.config import reload_settings, set_config_path
from .core.errors import WGSExtractError
from .core.file_limits import raise_nofile_limit
from .core.workspace_activity import WORKSPACE_LEASE_ARGUMENT, workspace_use

__all__ = ["main"]


def main(argv: Sequence[str] | None = None, *, admitted_by: str | None = None) -> None:
    raise_nofile_limit()
    configure_stdio_encoding()
    with ExitStack() as shutdown, ExitStack() as workspace:
        try:
            workspace.enter_context(workspace_use(admitted_by))
        except (OSError, WGSExtractError) as exc:
            print(f"Cannot use the workspace: {exc}", file=sys.stderr)
            raise SystemExit(1) from None
        _run(argv, workspace, shutdown)


def _run(argv: Sequence[str] | None, workspace: ExitStack, shutdown: ExitStack) -> None:
    tokens = list(sys.argv[1:] if argv is None else argv)
    try:
        set_config_path(config_path_from_argv(tokens))
        reload_settings()
    except WGSExtractError as exc:
        detail = " ".join(str(exc).splitlines())
        print(
            f"Configuration error: {detail} Edit the file directly or use "
            "--config PATH; config set/show are not supported.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None

    if version_only(tokens):
        from .cli.config_view import configured_thread_count

        configured_thread_count()
        show_version()
        return

    from .cli.help import print_full_help, run_help
    from .cli.parser import build_parser, parse_args

    parser, base_parser = build_parser(lazy=True)
    args, explicit_dests = parse_args(parser, base_parser, tokens)
    args._argv = tokens

    if args.full_help:
        print_full_help(parser)
        raise SystemExit(0)
    if args.command == "help":
        # Read-only and quiet: no run log, and --json prints the command
        # index rather than a result manifest.
        run_help(args, parser)
        return

    from .cli.bootstrap import (
        configure_logging,
        signal_handlers,
        start_parent_monitor,
    )
    from .core import stop
    from .core.command_migration import NewerDataError, refuse_newer_data
    from .core.process_registry import cleanup_processes
    from .core.run_log import RunLogError, run_logging

    configure_logging(debug=args.debug, quiet=args.quiet)
    shutdown.enter_context(signal_handlers())
    start_parent_monitor(args.parent_pid)

    if not (args.command == "sign" and getattr(args, "sign_cmd", None) == "verify"):
        # Before the run log and every other write.
        try:
            refuse_newer_data()
        except NewerDataError as exc:
            print(f"wgsextract: error: {exc}", file=sys.stderr)
            raise SystemExit(1) from None

    # The desktop starts its server before submitting a job and keeps it idle
    # between jobs. The app guards submissions; each worker owns its own lease.
    if (
        args.command == "serve"
        and args.parent_pid
        and os.getenv("WGSEXTRACT_GUI_APP_DATA")
    ):
        workspace.close()

    try:
        with run_logging(args, tokens):
            if hasattr(args, "func"):
                if (
                    args.command != "serve"
                    and not (
                        args.command == "library"
                        and getattr(args, "library_cmd", None) == "migrate"
                    )
                    and not (
                        args.command == "sign"
                        and getattr(args, "sign_cmd", None) == "verify"
                    )
                ):
                    from .core.command_migration import ensure_migrated

                    try:
                        ensure_migrated()
                    except NewerDataError as exc:
                        print(f"wgsextract: error: {exc}", file=sys.stderr)
                        raise SystemExit(1) from None
                    except Exception as exc:
                        import logging

                        logging.warning(
                            "Command-name migration failed; continuing "
                            "(run 'wgsextract library migrate' to retry): %s",
                            exc,
                        )
                from .cli.dispatch import dispatch_command

                dispatch_command(args, explicit_dests)
            else:
                parser.print_help()
    except KeyboardInterrupt:
        if stop.signum is None:
            raise
        cleanup_processes()
        raise SystemExit(128 + stop.signum) from None
    except RunLogError as exc:
        import logging

        logging.error("Cannot write persistent run log: %s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv and argv[0].startswith(WORKSPACE_LEASE_ARGUMENT):
        main(argv[1:], admitted_by=argv[0][len(WORKSPACE_LEASE_ARGUMENT) :])
    else:
        main(argv)
