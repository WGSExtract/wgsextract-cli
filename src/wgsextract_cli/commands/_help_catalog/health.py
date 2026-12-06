"""Help entries for ``health``."""

from . import _VCF_IN, CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "health acmg": _h(
        "acmg_annotated.vcf.gz (+ .tbi) with INFO ACMG_CLASS, ACMG_CRITERIA and "
        "ACMG_TRANSCRIPT, and acmg_summary.json; research only, not a diagnosis.",
        "wgsextract health acmg --vcf-input sample_vep.vcf.gz --research-acmg "
        "--sa-dir acmg_sa --gff3 Homo_sapiens.GRCh38.116.gff3.gz",
    ),
    "health pgx": _h(
        "<stem>.report.html and <stem>.phenotype.json from PharmCAT. With supplemental "
        "reference evidence, also <stem>.reference-evidence.json.",
        f"wgsextract health pgx {_VCF_IN}",
    ),
    "health callability": _h(
        "exon_callability.json (per gene: callable, partial, not readable or not "
        "run, with the sources and thresholds) and exon_callability.tsv (one row "
        "per coding exon).",
        "wgsextract health callability --vcf-input snps.vcf.gz",
        "wgsextract health callability --vcf-input sample.g.vcf.gz --genes BRCA1,STAR --download",
    ),
    "health cyp2d6": _h(
        "<stem>.cyrius.tsv/.json and <stem>.cyp2d6.pharmcat.tsv.",
        "wgsextract health cyp2d6 --input sample.cram --ref hg38.fa",
    ),
    "health paralogs": _h(
        "<stem>.paraphase.tsv, <stem>.paraphase.json (wgsextract.paraphase/1) and raw Paraphase outputs.",
        "wgsextract health paralogs --input sample.hifi.cram --ref hg38.fa",
    ),
    "health smn": _h(
        "<stem>.smn.tsv and <stem>.smn.json.",
        "wgsextract health smn --input sample.cram --ref hg38.fa",
    ),
    "health target-cnv": _h(
        "<stem>.target-cnv.tsv (per-target copy-number class, confidence and masking status).",
        "wgsextract health target-cnv --input sample.cram --bed targets.bed --ref hg38.fa",
        "wgsextract health target-cnv --input sample.cram --bed targets.bed --ref hg38.fa --download",
    ),
    "health hla": _h(
        "<stem>.t1k_genotype.tsv and <stem>.hla.pharmcat.tsv.",
        "wgsextract health hla --input sample.cram --ref hg38.fa --download",
    ),
    "health repeats": _h(
        "<stem>.str.tsv (or .parquet) and the caller's VCF/JSON.",
        "wgsextract health repeats --input sample.cram --ref hg38.fa",
        "wgsextract health repeats --input sample.cram --ref hg38.fa --caller longtr",
    ),
    "health pgs": _h(
        "<stem>.pgs.json (research-only score, matched coverage and missingness).",
        "wgsextract health pgs --input sample.g.vcf.gz --build GRCh38 --trait coronary-artery-disease",
        "wgsextract health pgs --input sample.g.vcf.gz --build GRCh38 --pgs-id PGS000018 --download",
    ),
    "health panel bed": _h(
        "<name>.<build>.bed (merged, sorted BED of gene targets, or exact RefSeq spans with --no-merge).",
        "wgsextract health panel bed --preset pharmacogenes --build hg38",
        "wgsextract health panel bed --genes BRCA1,BRCA2,CYP2D6 --pad-kb 50",
        "wgsextract health panel bed --panel panel.toml --no-merge --control-pool 10 --seed 7",
    ),
    "health panel check": _h(
        "Prints the resolved genes, coding lengths and any errors; writes no files.",
        "wgsextract health panel check --panel my_panel.toml",
        "wgsextract health panel check --panel my_panel.toml --build hg19",
    ),
    "health panel audit": _h(
        "<stem>.panel_audit.json and <stem>.panel_audit.tsv (or .parquet); research only.",
        "wgsextract health panel audit --panel my_panel.toml --vcf-input sample.vcf.gz --research-panel",
    ),
}
