## Fixes

- DeepVariant now reports when its container runs out of memory, with advice
  on retrying, even when Docker is slow to stop the container; before, a slow
  `docker kill` left only "docker failed (exit 137)"
  ([#796, out-of-memory report lost](https://github.com/WGSExtract/wgsextract-cli/issues/796)).
