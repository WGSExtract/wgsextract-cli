## Changed

- `ancestry admixture` and `qc contamination` now stage slow-storage alignments
  and CRAM references onto the budgeted local SSD working-copy cache, and cap
  parallel read workers to 1 when reading directly from slow storage to avoid
  disk-head contention
  ([#2082, SSD working copies](https://github.com/WGSExtract/wgsextract-cli/issues/2082)).
- Targeted alignment commands (`lineage mt`, `lineage y`, `lineage y-private`,
  `lineage y-str`, and `report hirisplex-s`) now reuse an existing SSD working
  copy when cached, or stream a bounded disposable indexed BAM slice onto SSD
  temp within the configured working-copy budget and delete it on exit.

## Fixes

- ZFS drive-speed detection now ignores non-payload `logs`, `cache`, and
  `spares` vdevs while still inspecting payload-capable `special` vdevs, falls
  back to `/usr/sbin/zpool` and `/sbin/zpool` when `zpool` is not on `PATH`,
  and handles empty or malformed platform storage probe responses cleanly.
