## Fixes

- On macOS 26 and later, repeated checks of a large download on a local exFAT
  drive now reuse its checksum during one run. WGS Extract checks the file again
  after any write, including one from another program with its modification time
  restored, and you can still eject the drive. FAT32 and network drives are
  checked in full each time
  ([#3046, download verification](https://github.com/WGSExtract/wgsextract-cli/issues/3046)).
- On a local exFAT drive, aligning with a saved minimap2 index no longer reads
  the reference FASTA twice to verify it when the same run has already checked
  it and can tell that it has not changed
  ([#3046, download verification](https://github.com/WGSExtract/wgsextract-cli/issues/3046)).
- On macOS, a path that spells a drive's name in different case, such as
  `/volumes/usb` for `/Volumes/USB`, no longer lets a changed download on an
  exFAT or network drive pass its checksum check
  ([#3046, download verification](https://github.com/WGSExtract/wgsextract-cli/issues/3046)).
