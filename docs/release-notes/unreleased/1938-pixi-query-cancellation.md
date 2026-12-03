## Fixes

- Cancelling a Pixi environment or package check now stops that caller even
  if Pixi has just returned an answer. Other callers can still use the answer
  ([#1938, Pixi query cancellation race](https://github.com/WGSExtract/wgsextract-cli/issues/1938)).
