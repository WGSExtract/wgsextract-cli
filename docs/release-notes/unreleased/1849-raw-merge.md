## New

- `microarray merge` combines 2 to 10 microarray RAW files on the same genome
  build into a merged superkit in common vendor formats (`23andme`, `ancestry`,
  `ftdna`, `myheritage`) or specific chip templates, with configurable conflict
  policies (`nocall`, `priority`, `majority`), diploid `XY` PAR and haploid
  male `X`/`Y`/`MT` handling, a conflict audit TSV, and an HTML summary report
  ([#1849, Extract: RAW microarray merge](https://github.com/WGSExtract/wgsextract-cli/pull/1849)).
