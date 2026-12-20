## Fixes

- DeepVariant and the other container callers now report an out-of-memory
  kill with its advice when stopping the container is slow; before, a slow
  `docker kill` left only "docker failed (exit 137)"
  ([#796, out-of-memory report lost](https://github.com/WGSExtract/wgsextract-cli/issues/796)).
