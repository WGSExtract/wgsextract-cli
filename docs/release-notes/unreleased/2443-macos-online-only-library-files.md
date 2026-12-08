## Fixes

- On macOS, library scans and imports no longer open online-only files marked
  dataless by iCloud Drive or another File Provider. Make the files available
  on this device before adding them. Jobs ask for approval before reading
  dataless files, and reference discovery skips them unless approved
  ([#2443, online-only library files](https://github.com/WGSExtract/wgsextract-cli/issues/2443)).
