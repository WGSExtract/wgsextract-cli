## Fixed

- On Windows ARM64, where the CLI can't be installed yet, setup now stops
  before it creates the Pixi folders `%LOCALAPPDATA%\WGSExtractPixi` and
  `~\.pixi`. Uninstalling the app didn't remove them
  ([#2951, Windows ARM64 app](https://github.com/WGSExtract/wgsextract-cli/issues/2951)).
