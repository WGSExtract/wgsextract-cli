"""Help entries for ``qc``."""

from . import _VCF_IN, CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "qc coverage": _h(
        "<input file name>_coverage.tsv (or <input file name>_samplecvg.json "
        "with --quick), or with --bins <input file name>_coverage_bins.tsv "
        "(depth bands, or .parquet with --format parquet) instead; with "
        "--with-bins both .tsv files. With --by, <input>_<bed>_target_coverage.tsv "
        "(depth per target) and <input>_<bed>_target_summary.txt (on- and "
        "off-target depth, enrichment and targets below --min-depth). --status "
        "writes nothing.",
        "wgsextract qc coverage --input sample.cram",
        "wgsextract qc coverage --input sample.cram --quick",
        "wgsextract qc coverage --input sample.cram --bins --format parquet",
        "wgsextract qc coverage --input sample.bam --by panel.bed --min-depth 20",
        "wgsextract qc coverage --input sample.cram --status",
    ),
    "qc fastqc": _h(
        "FastQC's <input>_fastqc.html and .zip (and --r2's); with --r2 and "
        "--multiqc, multiqc_report.html too.",
        "wgsextract qc fastqc --input sample_R1.fastq.gz",
        "wgsextract qc fastqc --input s_R1.fastq.gz --r2 s_R2.fastq.gz --multiqc",
    ),
    "qc fastp": _h(
        "<stem>_fp_1.fastq.gz (and _fp_2), <stem>_fastp.html and <stem>_fastp.json.",
        "wgsextract qc fastp --r1 sample_R1.fastq.gz --r2 sample_R2.fastq.gz",
    ),
    "qc multiqc": _h(
        "multiqc_report.html, in --outdir, else in the --input directory (or "
        "beside an --input file).",
        "wgsextract qc multiqc --input fastqc_reports/",
    ),
    "qc multiqc-metrics": _h(
        "wgsextract_*_mqc.json MultiQC custom-content files, in --outdir, else "
        "in the --input directory (or beside an --input file).",
        "wgsextract qc multiqc-metrics --input results/",
    ),
    "qc vcf": _h(
        "<input file name>.vcfstats.txt by default, <stem>.variantqc.html "
        "with variantqc, or <stem>.granite_qc.json with granite.",
        f"wgsextract qc vcf {_VCF_IN}",
        f"wgsextract qc vcf {_VCF_IN} --engine variantqc",
        f"wgsextract qc vcf {_VCF_IN} --engine granite",
    ),
    "qc contamination": _h(
        "<stem>.contamination.selfSM (FREEMIX) and <stem>.contamination.Ancestry.",
        "wgsextract qc contamination --input sample.cram",
        "wgsextract qc contamination --input sample.bam --sites 10k",
    ),
    "qc fake-data": _h(
        "fake.cram, fake.bam, fake.vcf or fake_R1/_R2.fastq.gz, and the fake "
        "reference.",
        "wgsextract qc fake-data --outdir out/fake --type bam,vcf --seed 1",
    ),
}
