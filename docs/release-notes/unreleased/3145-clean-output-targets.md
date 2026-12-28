## Fixes

- `pixi run clean` now refuses explicit targets outside the repository's
  `out/` and `tmp/` directories before deleting anything. Both directories
  themselves and their subdirectories remain valid targets; running without
  targets is unchanged ([#3145, cleanup targets](https://github.com/WGSExtract/wgsextract-cli/issues/3145)).
