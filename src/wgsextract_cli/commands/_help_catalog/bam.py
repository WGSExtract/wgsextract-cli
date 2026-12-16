"""Help entries for ``bam``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "bam identify": _h(
        "Prints the reference the file was aligned to; writes no files.",
        "wgsextract bam identify --input sample.bam",
    ),
}
