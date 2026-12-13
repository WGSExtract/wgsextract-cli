## Changed

- Cached Reference genomes, Reference data, and Installed programs status probes in the desktop daemon (`wgsextractd`) using filesystem stat keys with singleflight request deduplication, `force` refresh bypass, and immediate cache invalidation after reference, settings, or tool changes.
- Kept the last known snapshot visible while refreshing Reference genomes, Reference data, and Installed programs, with a stable non-shifting inline refresh indicator and widened desktop table layout.

## Fixed

- Eliminated vertical table jumping and redundant re-polls on Reference data and Reference genomes, prevented mid-token wrapping in Build and multi-build Status cells, and organized secondary verify and remove row actions cleanly.
- Fixed Starter reference files displaying Not installed when installed without a version marker, and prevented uninstalled catalog genomes from showing auxiliary sidecar file sizes instead of download size or Unknown.
