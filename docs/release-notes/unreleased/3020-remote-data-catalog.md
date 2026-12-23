## New

- Added opt-in remote `data-catalog.json` support so data packs (bootstrap,
  dbSNP, AADR, Ancestral Roots, lineage trees, gene maps, cytobands, and
  annotation databases) and the reference genome catalog can announce
  SHA-256-pinned updates between full application releases
  ([#3020, remote data catalog](https://github.com/WGSExtract/wgsextract-cli/issues/3020)).
  Offline defaults remain unchanged, incompatible entries are filtered by
  `min_app_version`/`max_app_version`, `wgsextract ref status` surfaces
  `update available` for outdated installed packs, and `wgsextract ref list`
  merges newly cataloged reference genomes with `seed_genomes.csv`.
