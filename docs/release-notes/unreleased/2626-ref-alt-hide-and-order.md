## Changed

- Refined reference genome catalog ordering and menu labels in `seed_genomes.csv`:
  - Basic mode keeps a single entry per genome (no `-Alt` rows), adds `hs37-` (`hs37- (human_g1k, tellmeGen)`) below `hs37d5` and `hs37` (`hs37 (1K Gen, MyHer)`), moves `T2Tv20u` above `THG1243v3`, moves `hs38a` and `hs38d1a` to Advanced mode above `hs38d1c`, and simplifies `hs37d5`, `hs38DH`, and `hs38d1t` labels.
  - Advanced mode pairs `NIH-Alt` immediately above matching `EBI-Alt` entries (`hs37d5`, `hs37-`) and places `T2Tv20` (`AWS-Alt`) directly above `T2Tv20u` (`AWS-Alt`)
  ([#2626, T2T-CHM13 v2.0 masked Y PAR catalog](https://github.com/WGSExtract/wgsextract-cli/issues/2626)).
