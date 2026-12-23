## Changed

- `dev fake-data` help and its command reference now explain why the default
  scaled data is unsuitable for an align-then-call round trip: its repetitive
  reference can yield MAPQ 0 and no variant calls. They point developers to a
  small unique-reference fixture with exact SNP truth. Generated data and
  caller filters are unchanged
  ([#2973, scaled test data](https://github.com/WGSExtract/wgsextract-cli/issues/2973)).
