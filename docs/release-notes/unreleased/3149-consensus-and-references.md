## Fixes

- Personal reports now say when the structural variant frequency table is unavailable instead of reporting zero carried variants.
- Consensus FASTA extraction and microarray export now handle insertions at deleted bases. Haploid extraction checks the supplied reference against the source contig's M5 checksum.
- Detailed inspection now excludes pseudoautosomal regions even when a later chromosome identifies the reference build. Indexing a consensus FASTA no longer changes which Y bases phasing samples.
- `consensus compare` now measures shared segments only within the requested region before applying the minimum length in centimorgans.
- Missing contigs no longer erase previous FASTA results. Failed phasing and reference N counting preserve both files in each output pair.
- Reference N counting no longer treats `>` in a split FASTA description as a new sequence. Resumed HTTP downloads now allow for clock differences between servers when checking file versions ([#3149, consensus and reference fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3149)).
