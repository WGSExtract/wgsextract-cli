## Changed

- `consensus to-gvcf`, `consensus dfasta`, and `consensus phase` now vectorize
  per-base sequence conversion, contig statistics, and phasing lookups with
  NumPy and sweep insertion contigs in linear time instead of scanning every
  insertion per window, keeping identical output with measured speedups on the
  10 Mb benchmark fixture of 13.9× for gVCF conversion, 46.7× for contig stats,
  8.0× for trio phasing, and 385× for window insertion sweeps
  ([#2643, vectorize diploid FASTA conversion and phasing](https://github.com/WGSExtract/wgsextract-cli/issues/2643)).
