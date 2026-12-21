## Fixes

- An empty or missing reference signature no longer matches a genome with no
  catalogue signature or an unindexed local FASTA. This prevents missing-reference
  hints from suggesting GRCh38 for a GRCh37 header when the signature is unavailable
  ([#2919, empty reference signatures](https://github.com/WGSExtract/wgsextract-cli/issues/2919)).
