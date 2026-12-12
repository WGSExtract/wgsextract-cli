## Fixes

- dFASTA jobs now list online-only reference FASTAs and their indexes for approval
  even when a large reference library and an oversized index or manifest prevent
  the server from confirming which reference the job will use
  ([#2580, reference approval in large libraries](https://github.com/WGSExtract/wgsextract-cli/issues/2580)).
