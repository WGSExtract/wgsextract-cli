## Fixes

- `reads realign --r1` now checks how much memory it takes to load a verified
  minimap2 index for long reads. It no longer requires enough RAM to build
  that index again ([#3022](https://github.com/WGSExtract/wgsextract-cli/issues/3022)).
