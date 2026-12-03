"""Messages for the panel commands."""

CLI_HELP = {
    "cmd_panel": "Turn gene lists and presets (pharmacogenes, HLA/MHC, autoimmune, ACMG SF, cardiac) into target regions, and check research panel files.",
    "cmd_panel-bed": "Export a gene BED for adaptive sampling or targeted analysis. Genes and presets are padded (default 100 kb each side), clipped and merged using bundled NCBI RefSeq annotations for hg38, T2T or hg19. Reports the panel's share of the genome; for MinKNOW, ONT advises under 5 percent (best under 1 percent).",
    "cmd_panel-check": "Validate a research panel and resolve its genes. The wgsextract.panel/1 TOML or JSON schema covers gene groups, variant filters, watched sites and haplotypes. Uses bundled NCBI RefSeq annotations to report coding lengths. Lists every problem with its location, and unknown or ambiguous gene names. Reads no sample data. Research use only.",
    "cmd_panel-audit": "Audit a local annotated genome: variant filters, optional weighted burden, coding callability and phased watches. Offline; research only.",
}
