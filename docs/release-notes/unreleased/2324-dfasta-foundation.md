## New

- Diploid consensus FASTA (`.dfna`, `.dfna.gz`, `.dfna.bgz`) files are now
  recognized across MyGenomes, the CLI input classifier, and the local server
  library, with `.fai`/`.gzi` index readiness checks, header provenance tags
  (`caller`, `uncalled`, `min_dp`, `min_gq`), and a shared indexed reader in
  `wgsextract_cli.core.raw.reader`
  ([#2324, dFASTA analysis and operations parity](https://github.com/WGSExtract/wgsextract-cli/issues/2324)).
