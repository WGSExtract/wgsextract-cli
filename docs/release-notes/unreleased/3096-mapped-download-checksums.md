## Fixes

- WGS Extract now detects changes made through an open memory mapping when
  checking a download against its recorded checksum. On Windows, it reads the
  file again on each check ([#3096, download checksums](https://github.com/WGSExtract/wgsextract-cli/issues/3096)).
