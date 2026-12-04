## New

- Outputs made from a My Genomes entry's files go to the entry's folder
  instead of `WGSEv6/` beside the lab's files (`output_directory` and
  `--outdir` still win), and outputs written elsewhere are added to the
  entry's catalog. `info` keeps its depth, reads, sex and other top-level
  figures with the file it measured, for `mygenomes show` and `list`
  ([#2071, My Genomes outputs and measurements](https://github.com/WGSExtract/wgsextract-cli/pull/2071)).
