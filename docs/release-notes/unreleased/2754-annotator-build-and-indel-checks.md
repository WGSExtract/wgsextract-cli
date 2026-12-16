## Fixes

- Allele annotators (`annotate gnomad`, `annotate cadd`, `annotate revel`,
  `annotate spliceai`, `annotate alphamissense`, `annotate pharmgkb`) and
  coordinate-only score tables (`annotate phylop`) now verify genome build
  concordance between the query VCF and the annotation resource even when no
  `--ref` reference FASTA is resolved, refusing mismatched builds and warning
  when build concordance cannot be confirmed. Without a reference FASTA, allele
  annotators match single-nucleotide variants only and report skipped indel and
  non-SNV records with a hint to pass `--ref` for left-alignment
  ([#2754, annotator build checks and indel safety without FASTA](https://github.com/WGSExtract/wgsextract-cli/issues/2754)).
