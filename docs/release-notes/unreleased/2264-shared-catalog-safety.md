## Fixes

- Library edits that write a shared My Genomes `genome-config.toml` now refuse
  symbolic-linked or online-only catalogs, keep a file's lab or generated
  origin when it moves to another person, and keep removed people's file
  records so lab originals stay protected from output deletion
  ([#2264](https://github.com/WGSExtract/wgsextract-cli/issues/2264)).
