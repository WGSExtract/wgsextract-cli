## Changed

- `microarray merge` and `microarray compare` read each chip template once per
  run instead of once per input file while identifying the chips, so a
  10-file merge of small kits takes about 20 s instead of about 80 s. Peak
  memory rises to about 650 MB on such runs; single-file commands such as
  `info chip` are unchanged
  ([#2297, faster test suite](https://github.com/WGSExtract/wgsextract-cli/issues/2297)).
