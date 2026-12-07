## Fixes

- Local server preflight (`/estimate`) and `deps ready` for
  `extract y-mt-extract --t2t` now accept subset CRAMs whose `@SQ` dictionary
  is a subset of the matching library FASTA, sample up to the runtime
  10,000-read pairing window (confirming zero paired reads for byte-capped
  single-end PacBio inputs), and apply the 8 MiB metadata guard before reading
  reference `.fai` indexes
  ([#2228, YFull T2T preflight false blocks](https://github.com/WGSExtract/wgsextract-cli/issues/2228)).
