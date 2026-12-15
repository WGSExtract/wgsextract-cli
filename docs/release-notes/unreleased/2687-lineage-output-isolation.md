## Fixes

- Server runs of `lineage/y`, `lineage/mt`, `lineage/y-str`,
  `ancestry/admixture`, `ancestry/relate`, and `extract/hirisplex-s` now
  isolate their default output directory per job whenever `--outdir` is
  omitted across Person pages, Tasks, API submissions, and analysis batches,
  preventing later people's runs from overwriting earlier saved
  `haplogrep_results.txt` and `yleaf/hg_prediction.hg` reports.
