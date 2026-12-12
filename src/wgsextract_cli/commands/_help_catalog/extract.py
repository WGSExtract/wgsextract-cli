"""Help entries for ``extract``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "extract hirisplex-s": _h(
        "{name}_hirisplex-s.csv (41 allele counts; no sample name or path).",
        "wgsextract extract hirisplex-s --input sample.vcf.gz",
    ),
    "extract region": _h(
        "Per chosen format: <input stem>_mtDNA|Y|Y_MT|autosomes_X.bam (+ .bai), "
        "<input stem>_MT|Y|Y_MT|autosomes_X.vcf.gz (+ .tbi) and .fasta.",
        "wgsextract extract region --input sample.cram --target ymt --formats bam,vcf",
        "wgsextract extract region --input sample.cram --target mt --formats fasta",
        "wgsextract extract region --input sample.cram --target autox --formats vcf,fasta",
    ),
}
