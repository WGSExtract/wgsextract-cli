"""Help entries for ``workflow``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "workflow run": _h(
        "The QC, lineage, variant and annotation outputs of each step, and a "
        "summary; analyze.steps.json records the completed steps.",
        "wgsextract workflow run --input sample.cram",
        "wgsextract workflow run --input sample.cram --force-step annotate",
        "wgsextract workflow run --vcf-inputs snps.vcf.gz sv.vcf.gz",
    ),
    "workflow batch": _h(
        "A batch CSV/TSV for 'workflow run --batch' (--output).",
        "wgsextract workflow batch --directory genomes/ --output batch.tsv",
    ),
}
