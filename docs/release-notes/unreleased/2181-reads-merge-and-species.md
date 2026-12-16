## Changed

- Use `wgsextract reads merge` for both BAM/CRAM merging (two or more positional
  alignment files) and FASTQ lane/run/mate merging (`--input <file>` or a
  positional FASTQ file with `--merge-lanes`, `--merge-runs`, or
  `--interleave`).
- Use `wgsextract reads align --species dog` or `--species cat` to align a
  dog's or cat's FASTQ reads against the species reference and call variants to
  a VCF. WGS Extract migrates saved jobs and results on first use after
  upgrading ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
