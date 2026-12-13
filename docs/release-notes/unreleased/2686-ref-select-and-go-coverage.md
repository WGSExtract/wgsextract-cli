## Fixes

- Reference auto-selection now derives the alignment sequence-dictionary MD5 from
  the header when callers omit it and prefers contig-compatible same-build
  FASTA files (such as UCSC `chr1..chr22` `hs38DH.fa.gz` over Ensembl `1..22`
  `hs38d1s.fa.gz`), preventing false mismatch failures during `consensus dfasta`,
  `call all`, and `ancestry admixture`
  ([#2686, contig-compatible reference selection and saved coverage in Go library snapshot](https://github.com/WGSExtract/wgsextract-cli/issues/2686)).
- The Go daemon's `/v1/library` and `/api/next/library` snapshots now attach
  verified saved coverage summaries (`coverage`, `depth`, and `depth_estimated`)
  from completed whole-file `info/calculate-coverage` and `info/coverage-sample`
  jobs and invalidate automatically when jobs finish or are removed.
