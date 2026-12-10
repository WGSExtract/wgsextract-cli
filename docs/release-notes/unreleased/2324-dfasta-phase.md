## New

- Added `wgsextract raw phase` (`api.raw.phase`) to phase a child's diploid consensus FASTA (`.dfna` / `.dfna.gz`) into maternal and paternal haploid FASTAs (`.hfna.gz` + `.fai`/`.gzi`) using one or both parent `.dfna` files via Mendelian transmission, including deletions, anchored insertions, `chrM`/`chrY` uniparental inheritance, and PAR-aware male `chrX` handling (#2324).
