"""Messages for the health commands."""

CLI_HELP = {
    "cmd_health": "Research-only clinical, pharmacogenomics, specialist gene/repeat, polygenic score and panel analyses; not medical advice or a diagnosis.",
    "cmd_health-acmg": "Research-only ACMG/AMP classes with fastVEP (opt-in); not a diagnosis.",
    "cmd_health-pgx": "Call star-allele diplotypes and drug-response phenotypes (CYP2C19, CYP2C9, DPYD, ...) with PharmCAT, and write its prescribing report (research only, not medical advice).",
    "cmd_health-callability": "Which coding exons of a gene list (ACMG SF by default) the sample's gVCF could read: callable, partial, not readable, specialist or not run.",
    "cmd_health-paralogs": "Type paralogous loci and copy number with Paraphase from PacBio HiFi or experimental, unvalidated ONT reads.",
    "cmd_health-smn": "Call SMN1/SMN2 copy number with SMNCopyNumberCaller for SMA carrier screening (one SMN1 copy: carrier; none: affected). Short-read ~30x WGS only; not a diagnosis.",
    "cmd_health-cyp2d6": "Call CYP2D6 star alleles, including copy-number and hybrid alleles, with Cyrius, and write a PharmCAT outside call. Cyrius's license allows noncommercial use only, and no distribution or modification.",
    "cmd_health-hla": "Call HLA class I and II alleles with T1K from reads in the MHC, and write a PharmCAT outside call for HLA-A/HLA-B. The first run downloads 45 MB.",
    "cmd_health-repeats": "Size the disease-causing repeats of ExpansionHunter's catalog (HTT, FMR1, C9ORF72, ...) with ExpansionHunter, or LongTR for Nanopore and PacBio reads, and flag those outside STRchive's normal range.",
    "cmd_health-target-cnv": "Screen BED targets for GC-normalized copy number from short-read WGS. Uses a matching indexed FASTA; masked targets are withheld except clear calls at curated deletion loci.",
    "cmd_health-pgs": "Score an additive PGS Catalog or custom file locally (research only, not medical advice).",
    "cmd_health-panel": "Turn gene lists and presets (pharmacogenes, HLA/MHC, autoimmune, ACMG SF, cardiac) into target regions, and check/audit research panel files (research only).",
    "cmd_health-panel-bed": "Export a gene BED for adaptive sampling or targeted analysis. Genes and presets are padded (default 100 kb each side), clipped and merged using bundled NCBI RefSeq annotations for hg38, T2T or hg19. Reports the panel's share of the genome; for MinKNOW, ONT advises under 5 percent (best under 1 percent).",
    "cmd_health-panel-check": "Validate a research panel and resolve its genes. The wgsextract.panel/1 TOML or JSON schema covers gene groups, variant filters, watched sites and haplotypes. Uses bundled NCBI RefSeq annotations to report coding lengths. Lists every problem with its location, and unknown or ambiguous gene names. Reads no sample data. Research use only.",
    "cmd_health-panel-audit": "Audit a local annotated genome: variant filters, optional weighted burden, coding callability and phased watches. Offline; research only.",
}
