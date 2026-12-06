"""Messages for the health commands."""

CLI_HELP = {
    "cmd_health": "Research-only clinical, pharmacogenomics, specialist gene/repeat, polygenic score and panel analyses; not medical advice or a diagnosis.",
    "cmd_health-acmg": "Research-only ACMG/AMP classes with fastVEP (opt-in); not a diagnosis.",
    "cmd_health-pgx": "Call star alleles and drug-response phenotypes with PharmCAT (research only). Covers CYP2C19, CYP2C9, DPYD and more; not medical advice.",
    "cmd_health-callability": "Report coding-exon callability of a gene list from a gVCF (ACMG SF by default). Classifies each exon as callable, partial, not readable, specialist or not run.",
    "cmd_health-paralogs": "Type paralogous loci and copy number with Paraphase (HiFi; experimental ONT).",
    "cmd_health-smn": "Call SMN1/SMN2 copy number with SMNCopyNumberCaller (research only). Short-read ~30x WGS only; not a diagnosis.",
    "cmd_health-cyp2d6": "Call CYP2D6 star alleles and copy number with Cyrius for PharmCAT. Cyrius's license allows noncommercial use only, with no distribution or modification.",
    "cmd_health-hla": "Call HLA class I/II alleles with T1K and write a PharmCAT outside call. The first run downloads 45 MB.",
    "cmd_health-repeats": "Size disease-causing repeats with ExpansionHunter or LongTR (STRchive ranges). Covers HTT, FMR1, C9ORF72 and the rest of the catalog.",
    "cmd_health-target-cnv": "Screen BED targets for GC-normalized copy number from short-read WGS. Uses a matching indexed FASTA; masked targets are withheld except clear calls at curated deletion loci.",
    "cmd_health-pgs": "Score a PGS Catalog or custom polygenic score locally (research only).",
    "cmd_health-panel": "Turn gene lists and presets into target BEDs, and check or audit research panels.",
    "cmd_health-panel-bed": "Export a gene BED for adaptive sampling or targeted analysis. Genes and presets are padded (default 100 kb each side), clipped and merged using bundled NCBI RefSeq annotations for hg38, T2T or hg19. Reports the panel's share of the genome; for MinKNOW, ONT advises under 5 percent (best under 1 percent).",
    "cmd_health-panel-check": "Validate a research panel and resolve its genes. The wgsextract.panel/1 TOML or JSON schema covers gene groups, variant filters, watched sites and haplotypes. Uses bundled NCBI RefSeq annotations to report coding lengths. Lists every problem with its location, and unknown or ambiguous gene names. Reads no sample data. Research use only.",
    "cmd_health-panel-audit": "Audit a genome against a research panel offline (research only). Combines variant filters, optional weighted burden, coding callability and phased watches.",
}
