"""Help entries for ``report``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "report make": _h(
        "<sample>_personal_report.html, .md and .json and <sample>_personal_report_findings.tsv "
        "(or .parquet with --format parquet) in the sample folder (or --outdir); "
        "evidence links are relative to the sample folder.",
        "wgsextract report make --genome HG002",
        "wgsextract report make --input sample.cram",
        "wgsextract report make --genome HG002 --gene-list acmg-sf-3.2",
        "wgsextract report make --genome HG002 --gene-list my_genes.bed",
        "wgsextract report make --workspace HG002 --results ~/wgs-out/HG002 --format parquet",
    ),
    "report diff": _h(
        "Prints what changed between the runs; writes no files. With --json, "
        "the result's details are the wgsextract.delta/1 document.",
        "wgsextract report diff --before old/HG002/HG002_personal_report.manifest.json "
        "--after HG002/HG002_personal_report.manifest.json",
        "wgsextract --json report diff --before old/clinvar_pathogenic.vcf.manifest.json "
        "--after clinvar_pathogenic.vcf.manifest.json",
    ),
    "report hirisplex-s": _h(
        "{name}_hirisplex-s.csv (41 allele counts; no sample name or path).",
        "wgsextract report hirisplex-s --input sample.vcf.gz",
    ),
}
