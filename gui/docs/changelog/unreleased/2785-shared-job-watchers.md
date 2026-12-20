## Fixed

- In the New UI Library, a running job that reports progress for only its
  current step shows a moving bar instead of an out-of-date percentage and
  time estimate ([#2785, job updates](https://github.com/WGSExtract/wgsextract-cli/issues/2785)).
- Microarray and HIrisPlex-S export pages no longer report an error while
  following a running export. Library files stop waiting for jobs that no
  longer exist.
