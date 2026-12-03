## Changed

- `vcf pharmcat` now records PharmCAT's activity scores in the result manifest.
  With `--alignment`, it looks for a unique matching indexed FASTA in the local
  reference library. If none or several match, use `--alignment-reference` with
  the original FASTA ([#1885, PharmCAT scores and reference matching](https://github.com/WGSExtract/wgsextract-cli/issues/1885)).
