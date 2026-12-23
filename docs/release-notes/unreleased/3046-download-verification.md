## Changed

- On Linux and macOS, repeated checks of a large download on a local exFAT
  drive can now reuse its checksum during one run. WGS Extract checks the
  file again after a write or when the drive cannot report changes
  ([#3046, download verification](https://github.com/WGSExtract/wgsextract-cli/issues/3046)).
