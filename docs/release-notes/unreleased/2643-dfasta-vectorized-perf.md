## Changed

- `consensus to-gvcf`, `consensus dfasta`, and `raw phase` now vectorize
  per-base sequence conversion, contig statistics, and phasing lookups with
  NumPy and sweep insertion contigs in linear time instead of scanning every
  insertion per window, cutting whole-genome runtimes from tens of minutes to
  under two minutes while keeping identical output
  ([#2643, vectorize diploid FASTA conversion and phasing](https://github.com/WGSExtract/wgsextract-cli/issues/2643)).
