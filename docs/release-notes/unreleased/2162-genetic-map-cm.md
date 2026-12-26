## New

- `qc segments` estimates cM with a genetic map for GRCh37, GRCh38 and T2T
  files. The map is bundled, so nothing is downloaded. It uses deCODE genetics'
  crossover rates, averaged over both sexes. `--cm-model linear` spreads each
  chromosome's cM evenly instead, which is also the default for builds without a
  map ([#2162, genetic-map cM](https://github.com/WGSExtract/wgsextract-cli/issues/2162)).
