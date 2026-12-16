"""'Next:' hints printed after a command succeeds on a terminal.

Placeholders, filled from the finished run (a hint whose placeholder can't be
filled is skipped):
  {source}  the input as given: --genome ID or --input PATH
  {bam}     the first BAM/CRAM the run wrote
  {vcf}     the first VCF the run wrote

tests/test_cli_help.py checks that every hint parses to a command.

Only suggest what suits any input: a Y haplogroup needs a male sample, so it
isn't suggested before the run has shown there is a Y chromosome.
"""

import os
import re
import shlex

_SAFE = re.compile(r"[\w@%+=:,./~-]+")


def quote(value: str) -> str:
    """value as one shell word: POSIX quoting, or double quotes on Windows."""
    if _SAFE.fullmatch(value):
        return value
    return f'"{value}"' if os.name == "nt" else shlex.quote(value)


_TO_CHIP = "wgsextract microarray {source} --formats 23andme_v5"
_MT = "wgsextract lineage mt {source}"
_CHECK_BAM = "wgsextract inspect --input {bam}"
_REPORT = "wgsextract report make {source}"
_ANNOTATE = (
    "wgsextract annotate clinvar --vcf-input {vcf}",
    "wgsextract annotate vep --input {vcf}",
)

INSPECT_NEXT_STEPS: dict[str, tuple[str, ...]] = {
    "alignment": (_TO_CHIP, _MT),
    "fastq": (
        "wgsextract reads align --r1 {fastq_r1} --r2 {fastq_r2}",
        "wgsextract reads align --r1 {fastq_single}",
    ),
    "vcf": ("wgsextract annotate clinvar --vcf-input {vcf_in}",),
    "dfasta": (_TO_CHIP, _MT),
}

NEXT_STEPS: dict[str, tuple[str, ...]] = {
    "inspect": (_TO_CHIP, _MT),
    "info coverage-sample": (_TO_CHIP,),
    "info calculate-coverage": (_TO_CHIP,),
    "microarray": (_MT,),
    "lineage y": (_MT,),
    "lineage mt": (_TO_CHIP, _REPORT),
    "reads basecall": ("wgsextract reads align --r1 {bam}",),
    "reads align": (_CHECK_BAM,),
    "reads realign": (_CHECK_BAM,),
    "call small": _ANNOTATE,
    "call all": _ANNOTATE,
    "vcf repair": _ANNOTATE,
    "annotate clinvar": (_REPORT,),
    "health pgx": (_REPORT,),
}
