## Fixes

- Recover from damaged alignment checkpoints, migration journal lines and reference installation artifacts instead of aborting or skipping repairs. Isolated migration reads UTF-8 BOM configuration files and stops before rewriting files if it cannot record an interrupted run.
- Bound Docker readiness queries and proxy connection setup, avoid a coverage subprocess pipe deadlock, and release files and child processes after setup failures.
- Handle malformed exon models, HLA allele names, annotation provenance indexes and contamination estimates without uncaught parsing errors. Require tensor input for Clair3 inference, tolerate cache bookkeeping contention and malformed Conda records, and support dbSNP index paths containing `#` ([#3157, core recovery fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3157)).
