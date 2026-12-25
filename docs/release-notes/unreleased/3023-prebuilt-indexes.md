## New

- `ref get` now downloads, SHA-256 verifies, and atomically extracts prebuilt
  FASTA sidecars (`.fai`, `.gzi`, `.dict`) when pinned for GitHub-hosted BGZF
  reference genomes, falling back to local `samtools` generation for `-Alt`
  mirrors, custom FASTAs, or unavailable/corrupt bundles
  ([#3023, prebuilt reference sidecars and dbSNP SQLite indexes](https://github.com/WGSExtract/wgsextract-cli/issues/3023)).
- `data get dbsnp` now downloads, SHA-256 verifies, decompresses, and
  atomically installs prebuilt `dbsnp_common_<build>.rsid.sqlite` lookup
  indexes when pinned for GRCh38, GRCh37, or T2T-CHM13, falling back to the
  local SQLite builder when offline, for custom VCFs, or on verification
  failure
  ([#3023, prebuilt reference sidecars and dbSNP SQLite indexes](https://github.com/WGSExtract/wgsextract-cli/issues/3023)).
