## Fixes

- VCF indexing refuses files with a missing BGZF end marker. The CLI and job server distinguish an incomplete final record or missing later contigs from a copy whose final record looks intact.
