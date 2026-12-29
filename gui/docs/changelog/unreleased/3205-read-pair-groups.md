## Fixed

- Read pairs in the library now use the library's filename rules: mates from
  different runs stay separate, while run-local pairs and Trim Galore pairs
  with chunk numbers group together. Labels retain sample case and processing
  suffixes. Companion metadata no longer links ambiguous duplicate names
  ([#3205, read naming](https://github.com/WGSExtract/wgsextract-cli/issues/3205)).
