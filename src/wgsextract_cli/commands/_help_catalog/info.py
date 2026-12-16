"""Help entries for ``info``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "info": _h(
        "Prints a summary and caches it as manifests/<input file name>.wgse_info.json; "
        "with --format also <input file name>_chromosomes and _qc (QC stats) "
        "as .tsv or .parquet.",
        "wgsextract info --input sample.cram",
        "wgsextract info --input sample.cram --detailed",
        "wgsextract info --input sample.cram --format parquet",
    ),
    "info gene": _h(
        "Prints the gene's span, transcripts, variant counts and exon coverage; "
        "--json has the full wgsextract.gene/1 document in details. With "
        "--export, <vcf stem>_<gene>_<filter>_variants.tsv.",
        "wgsextract info gene --gene BRCA1 --input sample.cram "
        "--vcf-input sample_annotated.vcf.gz",
        "wgsextract info gene --gene BRCA2 --vcf-input sample_annotated.vcf.gz "
        "--export clinvar-plp",
        "wgsextract info gene --gene CFTR --input sample.bam --min-depth 20 --json",
    ),
    "info chip": _h(
        "Prints the vendor, chip and matching --formats template; --detailed "
        "adds per-chromosome calls, zygosity, reference/variant rates, ploidy "
        "and allele breakdown and saves <stem>_raw_info.html; --list also "
        "saves known_chips.html (default: config output_directory, else "
        "config.toml's folder).",
        "wgsextract info chip --input genome_raw_data.txt",
        "wgsextract info chip --input genome_raw_data.txt --detailed",
        "wgsextract info chip --list",
    ),
}
