## Fixes

- Windows machine-wide installation now checks the Pixi executable it installed,
  rather than rejecting a successful installation because an older Pixi appears
  earlier on `PATH` ([#3155, installer audit](https://github.com/WGSExtract/wgsextract-cli/issues/3155)).
