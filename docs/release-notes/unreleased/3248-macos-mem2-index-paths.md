## Fixes

- Standalone macOS `wgse-bwa-mem2` now reports an error when an index path is too long or an index file cannot be written. It no longer reports success with missing index files or uses suffix-only filenames in the working directory. Supported-path index bytes and alignment records are unchanged ([#3248](https://github.com/WGSExtract/wgsextract-cli/issues/3248)).
