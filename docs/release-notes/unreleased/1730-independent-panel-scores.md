## Fixes

- Research panels can use `min_spliceai` or another predictor independently
  of `score_order` by leaving it out of the list. Predictors in the list
  still use the first valid score on the allele
  ([#1730, independent panel score clauses](https://github.com/WGSExtract/wgsextract-cli/issues/1730)).
