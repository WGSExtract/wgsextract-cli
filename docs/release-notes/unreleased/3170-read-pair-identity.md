## Fixes

- `reads align`, `qc fastp`, and `reads realign` with supplied read files now reject R1 and R2 that name the same file, including file links and linked folders, before starting tools. Distinct inputs and single-end reads keep their existing behavior ([#3170, FASTQ pair selection](https://github.com/WGSExtract/wgsextract-cli/issues/3170)).
