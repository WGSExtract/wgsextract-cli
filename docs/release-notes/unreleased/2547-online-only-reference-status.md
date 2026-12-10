## Fixes

- Reference status and verification now ask before reading online-only
  reference files such as dbSNP databases, gene maps, bootstrap manifests
  and fingerprints, yBrowse snapshots, and tabix indexes. Verification uses
  approved files instead of skipping their recorded fingerprints
  ([#2547](https://github.com/WGSExtract/wgsextract-cli/issues/2547)).
