## Fixes

- Full reference status and verification now ask before reading online-only
  reference files such as dbSNP databases, gene maps, bootstrap manifests
  and fingerprints, yBrowse snapshots, and tabix indexes. Inventory still
  works offline, and verification reads approved files instead of reporting
  a false digest mismatch
  ([#2547](https://github.com/WGSExtract/wgsextract-cli/issues/2547)).
