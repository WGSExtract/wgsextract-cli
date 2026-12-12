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

_TO_CHIP = "wgsextract microarray {source} --formats 23andme_v5"
_MT = "wgsextract lineage mt {source}"
_CHECK_BAM = "wgsextract info --input {bam}"
_REPORT = "wgsextract report {source}"
_ANNOTATE = (
    "wgsextract annotate clinvar --vcf-input {vcf}",
    "wgsextract annotate vep --input {vcf}",
)

NEXT_STEPS: dict[str, tuple[str, ...]] = {
    "info": (_TO_CHIP, _MT),
    "info coverage-sample": (_TO_CHIP,),
    "info calculate-coverage": (_TO_CHIP,),
    "microarray": (_MT,),
    "lineage y": (_MT,),
    "lineage mt": (_TO_CHIP, _REPORT),
    "reads basecall": ("wgsextract reads align --r1 {bam}",),
    "reads align": (_CHECK_BAM,),
    "reads realign": (_CHECK_BAM,),
    "vcf snp": _ANNOTATE,
    "call all": _ANNOTATE,
    "vcf indel": _ANNOTATE,
    "vcf repair": _ANNOTATE,
    "annotate clinvar": (_REPORT,),
    "health pgx": (_REPORT,),
}
