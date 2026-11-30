## Fixes

- WGS Extract raises the soft open-file limit on macOS and other POSIX
  systems when permitted. Sorts and merges that still exceed the available
  descriptors report how to proceed instead of waiting for samtools to fail
  with “Too many open files” ([#1724, samtools spill files](https://github.com/WGSExtract/wgsextract-cli/issues/1724)).
