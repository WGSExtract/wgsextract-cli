## New

- `mygenomes` catalogs each tester's lab results and what WGS Extract makes
  from them. `scan` groups lab folders into entries by the lab's sample IDs,
  header sample names and folders. Microarray raw data with no sequencing
  results becomes Microarray Singlets, grouped by tester name. Edit the plan,
  then `import` it; `list`, `show`, `add`, `remove` and `set` manage entries.
  Lab files are referenced in place and never deleted
  ([#2041, My Genomes library catalog](https://github.com/WGSExtract/wgsextract-cli/pull/2041)).
