## Fixes

- On Windows, `deps list` and the desktop Tools page no longer hide the Java 17
  install action just because a stale Pixi lockfile omits its environment. If
  installation reports an out-of-date lockfile, restore the one from your release
  ([#1725, Windows Java 17 detection](https://github.com/WGSExtract/wgsextract-cli/issues/1725)).
