"""Command preflight and output policy shared by the API, CLI and server."""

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

# Commands that only report: they mustn't create the configured output folder
# (it may be on a drive that isn't mounted), check inputs or need a temp dir.
# `sample` only reads and edits the small workspace file; `mygenomes` only
# its library's catalogs.
CLI_READ_ONLY_COMMANDS = frozenset(
    {"help", "config", "deps", "report-issue", "sample", "mygenomes", "serve"}
)


_NO_ALIGNMENT_PREFLIGHT = {
    *CLI_READ_ONLY_COMMANDS,
    "ref",
    "benchmark",
    "sign",
    "report",
    "fastq",
}


_NO_ALIGNMENT_PREFLIGHT_SUBCOMMANDS = frozenset(
    {
        ("qc", "fake-data"),
        ("reads", "archive"),
        ("reads", "restore"),
        ("reads", "split"),
    }
)


def checks_alignment_input(path: str) -> bool:
    """Whether the command at ``path`` (e.g. 'vcf snp') runs ``samtools
    quickcheck`` on a BAM/CRAM ``--input`` before its handler starts."""
    words = tuple(path.split())
    exempt = not words or words[0] in _NO_ALIGNMENT_PREFLIGHT
    return not exempt and words not in _NO_ALIGNMENT_PREFLIGHT_SUBCOMMANDS


def reports_status(args: object) -> bool:
    """Whether a ``--status`` run only reports on existing outputs: it neither
    reads its input nor makes its output folder."""
    return bool(getattr(args, "status", False))


# Arguments that name a command's primary input files, and their manifest role.
INPUT_ARGS = {
    "input": "input",
    "vcf_input": "vcf_input",
    "proband": "proband",
    "r1": "fastq_r1",
    "r2": "fastq_r2",
}


def input_role(command: str, dest: str) -> str:
    if command == "reads restore" and dest == "input":
        return "fastq_archive"
    return INPUT_ARGS[dest]


def card_wanted(command: str, requested: bool | None) -> bool:
    """Whether a run of ``command`` writes a result card: as ``requested``
    (--card/--no-card), else as config.toml's result_card. Help and settings
    commands never do, so a config that asks for cards doesn't litter the
    output folder with one per `config` run."""
    if command.split()[:1] and command.split()[0] in CLI_READ_ONLY_COMMANDS:
        return False
    if requested is None:
        from wgsextract_cli.core.config import settings

        return bool(settings.get("result_card", False))
    return requested
