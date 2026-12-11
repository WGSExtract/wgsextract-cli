## Fixes

- dFASTA jobs now list online-only reference FASTAs for approval even when the
  reference library has more than 256 entries and an oversized FASTA index
  prevents the server from confirming which reference the job will use
  ([#2580, reference approval in large libraries](https://github.com/WGSExtract/wgsextract-cli/issues/2580)).
