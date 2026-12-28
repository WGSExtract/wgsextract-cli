## Fixes

- Commands that reuse read lengths and depth estimates now discard measurements
  cached before one-base reads were included in sampling, without requiring an
  `inspect` run first. Library mean depth returns after the next
  `inspect --detailed` ([#3165](https://github.com/WGSExtract/wgsextract-cli/pull/3165)).
