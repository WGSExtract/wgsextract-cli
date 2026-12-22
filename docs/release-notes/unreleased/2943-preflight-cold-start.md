## Fixes

- `wgsextract serve` no longer restarts the first job check when Python takes
  more than 15 seconds to load its modules. The check can now finish within
  the original 30-second limit instead of timing out
  ([#2943, first job check](https://github.com/WGSExtract/wgsextract-cli/issues/2943),
  [#2948, invalid region](https://github.com/WGSExtract/wgsextract-cli/issues/2948)).
