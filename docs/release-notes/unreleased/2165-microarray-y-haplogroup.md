## New

- `lineage y` now accepts microarray files, such as 23andMe and AncestryDNA
  downloads, and places them on the Y tree with Clade Finder-style scoring. The
  file must establish its genome build and strand; uncertain calls stay unknown.
  Expect a broader branch than from sequencing
  ([#2165, Clade Finder engine](https://github.com/WGSExtract/wgsextract-cli/issues/2165)).
- `lineage y --cross-check` also scores Yleaf's evidence with Clade Finder-style
  scoring and records whether the two agree on each tree.
- Clade Finder-style reports list the best-scoring clade on another branch, to
  show how clear the placement is.
