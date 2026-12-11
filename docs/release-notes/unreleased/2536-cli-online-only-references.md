## Changed

- On macOS and Windows, CLI commands refuse to open unapproved online-only
  reference files. Make the named files available on this device first, or pass
  `--allow-online-only PATH` for each exact file you allow the cloud provider
  to download in that run. The flag does not approve a folder, other reference
  files, or public reference downloads. Ordinary sample inputs you select and
  their sidecars work as before
  ([#2536, online-only CLI reference reads](https://github.com/WGSExtract/wgsextract-cli/issues/2536)).
