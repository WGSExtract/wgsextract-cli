## Fixes

- The Windows compatibility shim now preserves the sequential file position
  for reads and writes at explicit offsets. Installed tools will pick up
  the fix once their packages are rebuilt and repinned
  ([#1750, Windows positioned I/O](https://github.com/WGSExtract/wgsextract-cli/issues/1750)).
