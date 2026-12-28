## Fixes

- `lineage y-private` checks the chrY reference against the cFASTA checksum
  when present. Its VCF now includes only alleles that passed the filters for
  each record, and a failed compression or indexing step preserves the previous
  VCF and index.
- `lineage mt` no longer treats incomplete CHM13 genotypes as called. Mapping a
  CHM13 VCF to the rCRS needs a reference-only call and a call at position 9631.
- Annotation filters no longer interfere with each other when writing to the
  same folder. `annotate custom` preserves its inputs, `annotate chain` removes
  obsolete indexes, and replacing a resource without changing its size or
  modification time now refreshes its cached annotations.
- Commands remove their temporary `.wgse_publish-*.guard` files when they
  finish writing results.
- `health hla` uses only the current T1K results. `health cyp2d6` keeps the
  previous reports if Cyrius produces an incomplete pair. Both commands
  keep manually curated PharmCAT files when they have no calls to export
  ([#3150, lineage, annotation and typing results](https://github.com/WGSExtract/wgsextract-cli/issues/3150)).
