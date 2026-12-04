## Fixes

- Jobs using the same account and per-user data directory now share SSD
  working-copy reservations across cache directories on one device (volume
  serial on Windows), Btrfs filesystem (UUID or mount source on Linux), or ZFS
  pool (Linux). Different accounts or per-user data directories are independent,
  as are separate macOS APFS volumes in the same container. A job uses the
  original input if its copy and the active reservations would not fit
  ([#2116, shared SSD reservations](https://github.com/WGSExtract/wgsextract-cli/issues/2116)).
