## New

- Added `wgsextract raw compare` to compare two diploid consensus FASTA
  (`.dfna` / `.dfna.gz`) files—covering SNVs, deletions, and insertion contigs
  with fast equal-chunk skipping and `--region` filtering—or to compare a
  `.dfna` file directly against a consumer microarray RAW export, producing a
  mismatches TSV, HTML report, and GUI Result Card
  ([#2324, dFASTA analysis and operations parity](https://github.com/WGSExtract/wgsextract-cli/issues/2324)).
