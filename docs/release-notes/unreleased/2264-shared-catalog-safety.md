## Fixes

- Library edits that write a shared My Genomes `genome-config.toml` now refuse
  symbolic-linked or online-only catalogs, keep a file's lab or generated
  origin when it moves to another person, and keep removed people's file
  records so lab originals stay protected from output deletion
  ([#2264](https://github.com/WGSExtract/wgsextract-cli/issues/2264)).
- Adding a file to a person, a folder scan and import, and the one-time move
  of older library edits into `genome-config.toml` keep a lab original as lab
  instead of marking every file in the My Genomes library as generated.
  Removing a person no longer deletes an online-only, unreadable or linked
  catalog, and catalog saves replace the file whole and refuse to overwrite a
  concurrent edit
  ([#2264](https://github.com/WGSExtract/wgsextract-cli/issues/2264)).
