## New

- `typing str --catalog` can use the same simple repeat loci on short and long
  reads, with automatic `chr` prefix matching. Use `--x-copies 1|2` to set the
  X chromosome copy count without inferring sex from coverage
  ([#1888, portable STR catalogs](https://github.com/WGSExtract/wgsextract-cli/issues/1888)).
