## New

- `vcf chain-annotate --continue-on-error` publishes annotations that succeed,
  reports unavailable or failed tracks in the result manifest, and keeps
  intermediates for retrying the chain ([#1887, best-effort annotation](https://github.com/WGSExtract/wgsextract-cli/issues/1887)).
