"""Static read-only command sets shared by API runtime, CLI dispatch and server."""

from __future__ import annotations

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
        "lookup variant",
        "sample show",
        "mygenomes list",
        "mygenomes show",
        "mygenomes scan",
        "ref status",
        "ref recheck",
        "ref library-list",
        "report diff",
        "example-genome list",
        "tools check",
        "tools list",
    }
)

# Commands that only report: they mustn't create the configured output folder
# (it may be on a drive that isn't mounted), check inputs or need a temp dir.
# `sample` only reads and edits the small workspace file; `mygenomes` only
# its library's catalogs.
CLI_READ_ONLY_COMMANDS = frozenset(
    {"help", "config", "report-issue", "sample", "mygenomes", "serve"}
)

CLI_READ_ONLY_SUBCOMMANDS = frozenset(
    {
        "tools check",
        "tools list",
        "tools ready",
        "tools needs",
        "tools install",
        "tools remove",
    }
)


def is_cli_read_only(command: str) -> bool:
    """Whether ``command`` only reports or manages non-sample state: mustn't
    create the configured output folder, write a result card, or touch a
    sample workspace."""
    words = command.split()
    if not words:
        return False
    return words[0] in CLI_READ_ONLY_COMMANDS or command in CLI_READ_ONLY_SUBCOMMANDS


CALL_TYPES = ("snp", "indel", "sv", "cnv")


def call_types(value: str) -> list[str]:
    """``--types``' variant types, each once, in ``CALL_TYPES`` order."""
    from wgsextract_cli.core.utils import UsageError

    given = {t.strip().lower() for t in value.split(",")} - {""}
    unknown = sorted(given - set(CALL_TYPES))
    if unknown or not given:
        raise UsageError(
            f"--types takes a comma-separated list of {', '.join(CALL_TYPES)}"
            + (f"; not {', '.join(unknown)}." if unknown else ".")
        )
    return [t for t in CALL_TYPES if t in given]
