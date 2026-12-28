## Fixes

- `health repeats` no longer reports a disease based on a custom repeat's
  name alone. The genome build, chromosome, interval and repeat motif must
  match a disease repeat in the bundled catalog. Other repeats keep their
  measured sizes and are marked `unclassified`, not `normal`
  ([#3151, custom repeat catalogs](https://github.com/WGSExtract/wgsextract-cli/issues/3151)).
