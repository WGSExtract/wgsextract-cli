## Fixes

- `microarray to-vcf` now refuses a file whose header names more than one genome
  build, unless its coordinates match a known chip version exactly.
- `microarray to-vcf` and `report hirisplex-s` now recognize a strand line however
  it is spaced, such as `#strand:reverse`. A header that states both strands no
  longer counts as forward
  ([#2165, Clade Finder engine](https://github.com/WGSExtract/wgsextract-cli/issues/2165)).
