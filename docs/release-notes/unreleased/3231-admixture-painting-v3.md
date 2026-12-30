## Changed

- `ancestry admixture --paint` now uses the K=7 (`continental`) and K=12
  (`subcontinental`) ADMIXTURE allele frequencies directly on both whole genomes
  and microarrays via the new chip-site painting reference
  `wgsextract-ancestry-painting-hgdp1kg-v3.npz` (`ancestry-painting-3`, 1.75M
  sites), unlocking sub-continental (K=12) chromosome painting for microarrays
  and aligning continental painting with the genome-wide K=7 table
  ([#3231, chip-site K=7 and K=12 ADMIXTURE painting reference](https://github.com/WGSExtract/wgsextract-cli/issues/3231)).
