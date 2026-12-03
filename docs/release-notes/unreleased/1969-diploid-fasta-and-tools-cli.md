## Changed

- `raw to-fasta` and `raw from-fasta` now use the simplified diploid consensus
  FASTA (`.dfna`) encoding: IUPAC codes (`ACGT`, `RYSWKM`, `BDHV`), `-` for
  homozygous deletions, and `N` for all unread or undetermined positions (no `.`
  character), reserving lowercase strictly for insertion anchor bases
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- `deps list` now reports `WGSExtract-cli` first as a mandatory entry with its
  version, path, and runtime provenance
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).

## Removed

- Removed the `--mask-ref-n` option from `raw to-fasta` now that lowercase is
  used solely for insertion anchors
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
