## Fixes

- Keep CASAVA mate metadata when a FASTQ header uses a tab separator followed by a space in its comment.
- Report orphan R2 files without selecting or saving them as R1 inputs. An R2 beside an unlabelled FASTQ requires an explicit choice instead of silently selecting either file. A later R1 can complete the pair. Reject read pairs that name the same file, including through symbolic or hard links.

- Preserve completed alignment work when its checkpoint is damaged. Recover intact migration journal entries and repair reference installation artifacts, rebuilding missing imputation maps and indexes from local files instead of downloading the panel again. Isolated migration reads UTF-8 BOM configuration files. Every explicit migration stops before rewriting files if it cannot record an interrupted run; automatic migration waits until the next start.
- Bound Docker readiness queries and proxy connection setup, avoid a coverage subprocess pipe deadlock, and release files and child processes after setup failures.
- Handle malformed exon models, HLA allele names, annotation provenance indexes and contamination estimates without uncaught parsing errors. Require tensor input for Clair3 inference, tolerate cache bookkeeping contention and malformed Conda records, and support dbSNP index paths containing `#` ([#3157, core recovery fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3157)).
