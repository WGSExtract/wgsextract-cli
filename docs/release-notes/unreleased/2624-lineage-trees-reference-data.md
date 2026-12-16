## New

- `wgsextract ref yleaf --install/--delete` and `wgsextract ref haplogrep --install/--delete` install or remove all built-in Y-DNA and mtDNA trees for each caller, and `wgsextract ref status` and `wgsextract tools needs` now report their installation state ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).
- `lineage y` and `lineage mt` accept comma-separated `--tree` lists to call multiple trees in a single alignment/VCF pass, and HTML result cards now include a **Haplogroups by tree** table with direct links to each tree's public site ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).

## Removed

- Dropped the legacy `yfull_v10` Y-DNA tree option in favor of the pinned YFull YTree release (`yfull`) ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).
