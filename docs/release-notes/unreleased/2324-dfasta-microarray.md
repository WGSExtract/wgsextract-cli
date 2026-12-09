## New

- `wgsextract microarray` now accepts diploid consensus FASTA (`.dfna` /
  `.dfna.gz`) files directly, extracting target-site genotypes via the indexed
  reader (`core/raw/dfasta_targets.py`) to produce CombinedKit, consumer vendor
  formats, and AADR PLINK/EIGENSTRAT exports matching gVCF/BAM runs
  ([#2324, dFASTA analysis and operations parity](https://github.com/WGSExtract/wgsextract-cli/issues/2324)).
