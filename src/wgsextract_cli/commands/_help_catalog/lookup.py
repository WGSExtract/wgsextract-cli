"""Help entries for ``lookup``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "lookup variant": _h(
        "Prints the genotype, evidence state and report findings; writes no "
        "files (--json: the wgsextract.lookup/1 document in details).",
        "wgsextract lookup variant --input sample.vcf.gz --rsid rs429358",
        'wgsextract lookup variant --input sample.vcf.gz --locus "GRCh38:chr19:44908684:T>C"',
        "wgsextract lookup variant --input sample.vcf.gz --gene APOE --json",
    ),
    "lookup gene": _h(
        "Prints the gene's span, transcripts, variant counts and exon coverage; "
        "--json has the full wgsextract.gene/1 document in details. With "
        "--export, <vcf stem>_<gene>_<filter>_variants.tsv.",
        "wgsextract lookup gene --gene BRCA1 --input sample.cram "
        "--vcf-input sample_annotated.vcf.gz",
        "wgsextract lookup gene --gene BRCA2 --vcf-input sample_annotated.vcf.gz "
        "--export clinvar-plp",
        "wgsextract lookup gene --gene CFTR --input sample.bam --min-depth 20 --json",
    ),
}
