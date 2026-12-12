## Added

- Added single-entry **Yleaf Y-DNA Trees** and **Haplogrep Mito Trees** rows to **Reference Data** (each installing or removing all trees for that caller), and wired missing lineage trees into the **Cancel / Continue / Install and Continue** prerequisites dialog ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).
- Result cards for Yleaf and Haplogrep now render clickable public tree links matched to each called tree ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).

## Changed

- Promoted **Y tree** and **Mito tree** (renamed from **Haplogrep tree**, with `mitotree-rcrs` labeled **FamilyTreeDNA**) to Basic mode as inline multi-select checkboxes with non-commercial-use tooltips on the FamilyTreeDNA options, and removed the **Allow missing public-data downloads** checkbox from Ancestry and Admixture ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).

## Removed

- Removed the legacy **YFull 10.01** option from the Classic UI Y tree selector ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).
