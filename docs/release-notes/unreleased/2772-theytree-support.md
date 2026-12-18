## New

- `lineage mt` now supports custom Haplogrep 3 trees via `[mt_trees.<id>]` tables
  in `config.toml` and `--tree-file` pointing to a `tree.yaml` file or folder
  ([#2772, TheYtree Y-DNA and mtDNA support](https://github.com/WGSExtract/wgsextract-cli/issues/2772)).
- Added `scripts/build_theytree_tree.py` to convert local TheYtree Y-DNA and
  mtDNA snapshots into native Yleaf and rCRS-rooted Haplogrep 3 tree folders,
  plus opt-in outbound `--tree-links` support for `www.theytree.com`
  ([#2772, TheYtree Y-DNA and mtDNA support](https://github.com/WGSExtract/wgsextract-cli/issues/2772)).
