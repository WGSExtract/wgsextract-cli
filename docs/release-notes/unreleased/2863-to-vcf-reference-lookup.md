## Changed

- `microarray to-vcf` reads reference bases from a local FASTA about three
  times faster, so a full 23andMe export takes roughly 30 s instead of 43 s.
  The output is unchanged
  ([#2863, slow reference lookup](https://github.com/WGSExtract/wgsextract-cli/issues/2863)).
