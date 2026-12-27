## Changed

- The server's `VariantPage` response (`/v1/variants`, saved variant tables and
  MCP `query_variants`) now has a closed schema. Its rows still accept any
  column, and the responses themselves are unchanged
  ([#2839, generated Go response models](https://github.com/WGSExtract/wgsextract-cli/issues/2839)).
