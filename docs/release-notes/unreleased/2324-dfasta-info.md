## New

- Added `wgsextract raw info` (and automatic `wgsextract info --input <file.dfna.gz>`
  routing) to inspect diploid consensus FASTA files: fast header/index summaries
  by default, and `--detailed` single-pass per-contig callability, heterozygosity,
  indel counts, biological sex/ploidy inference, integrity and `--verify-md5`
  checks, plus a standalone HTML report and GUI Result Card
  ([#2324, dFASTA analysis and operations parity](https://github.com/WGSExtract/wgsextract-cli/issues/2324)).
