## Fixes

- When more than one PacBio read BAM matches, the CLI points to `fastq_r1` in `genome-config.toml`, and the app no longer suggests changing the alignment default. Run warnings for `reads align` and `qc fastp` say when a read set was picked automatically ([#3197, read-set notes](https://github.com/WGSExtract/wgsextract-cli/issues/3197)).
