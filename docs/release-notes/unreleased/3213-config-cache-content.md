## Fixes

- Configuration reads now check file contents before reusing cached settings, so edits are not missed when the file's size and timestamps stay unchanged, as can happen on Windows ReFS ([#3213](https://github.com/WGSExtract/wgsextract-cli/issues/3213)).
