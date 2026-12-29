## Fixes

- Library read defaults are selected and saved as one choice, preventing missing mates from being replaced with files from another lane. Unavailable saved files are retained, and alignment- or variant-only commands no longer add read defaults.
- `library set --r1 PATH --r2 PATH` selects an explicit pair, including unlabelled files. Labelled R1/R2 `--primary` edits are applied together. Conflicting legacy registry defaults remain unresolved instead of being combined silently ([#3170, FASTQ pair selection](https://github.com/WGSExtract/wgsextract-cli/issues/3170)).
- Read-name matching keeps run identifiers distinct and uses the final mate marker, including numeric `_1`/`_2` suffixes, rather than an earlier R1/R2 token in the run name.
