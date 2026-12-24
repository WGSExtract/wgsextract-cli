## Fixes

- When a reference is missing, methylation pileup, consensus FASTA conversion, relatedness, and health and QC commands that use alignments explain how to find and install it. So do unaligned BAM conversion and read merge and repair when they work with CRAM. These errors exit with code 3 ([#2787](https://github.com/WGSExtract/wgsextract-cli/issues/2787)).
- If you give `--ref` a FASTA path that does not exist, the missing-reference error names that path.
