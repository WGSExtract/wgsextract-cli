## Fixed

- Settings pages and remote-access checks no longer use old values when `config.toml` is edited without its size or timestamps changing, as can happen on Windows ReFS ([#3213](https://github.com/WGSExtract/wgsextract-cli/issues/3213)).
- On supported Windows filesystems, saving settings can replace `config.toml` while another request finishes reading the old file ([#3213](https://github.com/WGSExtract/wgsextract-cli/issues/3213)).
