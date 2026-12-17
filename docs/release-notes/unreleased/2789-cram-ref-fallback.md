## Fixes

- `qc coverage` and `inspect` no longer fall back to a wrong-build reference
  FASTA when a CRAM's matching reference genome is not installed; they now
  report the missing reference genome and how to install it
  ([#2789, CRAM reference fallback](https://github.com/WGSExtract/wgsextract-cli/issues/2789)).
