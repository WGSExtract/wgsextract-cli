## Fixes

- Reheadering a BAM to add a missing read-group sample name now writes and
  indexes a sibling temporary BAM before atomically replacing both the BAM and
  its index, so an interruption never leaves a new BAM beside a stale index
  ([#2758](https://github.com/WGSExtract/wgsextract-cli/issues/2758)).
- Reference library ploidy files are now staged to a sibling temporary file,
  synced and atomically moved into place, and empty or comment-only ploidy
  files are no longer counted as installed and are regenerated cleanly
  ([#2758](https://github.com/WGSExtract/wgsextract-cli/issues/2758)).
