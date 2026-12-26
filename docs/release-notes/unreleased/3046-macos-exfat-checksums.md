## Fixes

- On macOS 26 and later, repeated checks of a large download on a local exFAT
  drive now reuse its checksum during one run. WGS Extract checks the file again
  after any write, including one from another program with its modification time
  restored, and you can still eject the drive. FAT32 and network drives are
  checked in full each time
  ([#3046, download verification](https://github.com/WGSExtract/wgsextract-cli/issues/3046)).
- Aligning with a saved minimap2 index no longer reads the reference FASTA twice
  to verify it when the same run has already checked it and can tell that it has
  not changed
  ([#3046, download verification](https://github.com/WGSExtract/wgsextract-cli/issues/3046)).
