## Changed

- Classic reuses the daemon's parsed settings when loading configuration,
  resolving output folders and checking disk use. Saved settings and external
  file edits are still picked up on the next read.
