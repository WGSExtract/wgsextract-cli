## Changed

- Consolidated `wgsextract qc multiqc-metrics` into
  `wgsextract qc multiqc --metrics-only` (`qc/multiqc` with
  `metrics_only=True`, `api.qc.multiqc(api.MultiqcParams(..., metrics_only=True))`)
  and retired `qc multiqc-metrics` without CLI or HTTP aliases. MultiQC still
  does not need to be installed when `--metrics-only` is set. WGS Extract
  migrates saved jobs, manifests, and reports on disk on first use after
  upgrading ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
