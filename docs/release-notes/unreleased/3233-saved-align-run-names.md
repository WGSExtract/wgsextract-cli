## Fixes

- `reads align --genome` now retains earlier `R1`/`R2` run labels in saved human and pet read pairs such as `run.R1.sample_1_val_1.fq` and `run.R1.sample_2_val_2.fq`. This keeps results from different runs separate. Other output names, existing files, read selection and grouping, and app/API naming are unchanged ([#3233, saved read-pair output names](https://github.com/WGSExtract/wgsextract-cli/issues/3233)).
