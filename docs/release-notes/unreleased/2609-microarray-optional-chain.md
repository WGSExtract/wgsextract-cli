## Fixes

- `microarray` can generate 23andMe kits and CombinedKit v5 (`all`) offline on
  GRCh37 without the hg18-to-hg19 liftOver chain. When building the combined
  target, it names the templates whose markers it skips because a chain is
  missing. If you explicitly request an affected format, such as FTDNA v1
  Affymetrix or CombinedKit v3, the error names the format and tells you how to
  install the chain or omit that format
  ([#2609, missing microarray chain](https://github.com/WGSExtract/wgsextract-cli/issues/2609)).
