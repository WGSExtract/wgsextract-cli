## Fixes

- On Linux without a machine ID, which is mostly minimal containers, save
  and index-build locks still record the boot and PID namespace. Another
  container sharing the computer's name, but not its process IDs, can no
  longer take a lock that's still in use. Without a machine ID, a lock left
  from before a restart or from another container isn't cleared
  automatically: when a save times out, the message says to delete the
  lock if no run is using it, and an index-build lock expires after seven
  days
  ([#2354, lock identity without a machine ID](https://github.com/WGSExtract/wgsextract-cli/issues/2354)).
