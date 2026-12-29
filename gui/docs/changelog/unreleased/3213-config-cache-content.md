## Fixed

- Settings pages and remote-access checks no longer use old values when `config.toml` is edited without its size or timestamps changing, as can happen on Windows ReFS ([#3213](https://github.com/WGSExtract/wgsextract-cli/issues/3213)).
- On Windows, saving settings no longer fails because a settings page or remote-access check is still reading `config.toml`. This works on NTFS and ReFS drives ([#3213](https://github.com/WGSExtract/wgsextract-cli/issues/3213)).
