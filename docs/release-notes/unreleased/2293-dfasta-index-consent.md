## Fixes

- Server jobs now ask before opening online-only dFASTA indexes (`.fai` and
  `.gzi`) and refuse to open an index that became online-only after admission
  unless it was approved ([#2293](https://github.com/WGSExtract/wgsextract-cli/issues/2293)).
