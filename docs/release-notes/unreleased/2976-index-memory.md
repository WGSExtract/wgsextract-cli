## Fixes

- On Linux, WGS Extract now checks the memory limit for the run before building
  a missing bwa-mem2 index, even when the computer has more RAM
  ([#2976](https://github.com/WGSExtract/wgsextract-cli/issues/2976)).
