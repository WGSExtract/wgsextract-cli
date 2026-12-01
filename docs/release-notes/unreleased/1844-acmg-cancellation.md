## Fixes

- `ref acmg-data` stops queued builds on cancellation and no longer reports
  transfer errors caused by cancellation as build failures. Cancelling a gnomAD
  stream also closes its subprocess pipe.
