## Changed

- Updated Classic UI and New UI MultiQC forms and saved-job reopening to use
  `qc multiqc --metrics-only` (`qc/multiqc` with `metrics_only: true` and
  `recipe_selector: "metrics"`) instead of the retired `qc multiqc-metrics`
  command ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
