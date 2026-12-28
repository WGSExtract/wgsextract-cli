## Fixed

- Commands that reuse read lengths and depth estimates now discard measurements
  cached before one-base reads were included in sampling, without requiring an
  `inspect` run first. Internal sampling-version fields no longer appear in
  inspection result details ([#3165](https://github.com/WGSExtract/wgsextract-cli/pull/3165)).
