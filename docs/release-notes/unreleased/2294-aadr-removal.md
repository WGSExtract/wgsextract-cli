## Fixes

- If an AADR installation is still running after 30 seconds, `data remove aadr`
  and `data remove microarray-targets` now leave the files in place and ask you
  to try again ([#2294, concurrent removal](https://github.com/WGSExtract/wgsextract-cli/issues/2294)).
