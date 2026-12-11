## Changed

- **DNA test files** use the reference bootstrap's prebuilt microarray targets
  and liftOver chains. Update the bootstrap on the Reference page (v1.0.0)
  before generating files. The "Allow missing public-data downloads" checkbox
  is gone from DNA test file generation, and **Lift over** no longer offers a
  chain download: everything ships with the bootstrap
  ([#2609, missing hg18ToHg19 chain on a GRCh37 run](https://github.com/WGSExtract/wgsextract-cli/issues/2609)).
