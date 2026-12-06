## Added

- **New UI DNA-test export (`#dna-test` and `#tools/microarray`)**: added **Select Recommended**,
  **Select All**, and **Select None** quick-selection presets, the complete Classic vendor and chip
  revision matrix (CombinedKit v3/v5, 23andMe, AncestryDNA, FamilyTreeDNA autosomal and Y-only,
  Living DNA, MyHeritage, tellmeGen, Genera, MTHFR Genetics, meuDNA, SelfDecode, and Nucleus
  Genomics with Build 36/38 footnotes), and an opt-in **Reich Lab · Research panels** (AADR HOv1,
  1240K, and 2M) section. AADR 2M stays disabled until its ~135 MB SNP panel is installed locally
  via the existing explicit download consent flow or **Reference data**, and missing local
  `microarray-targets` data links directly to **Reference data** while keeping exports offline by
  default ([#2201](https://github.com/WGSExtract/wgsextract-cli/issues/2201)).

## Changed

- **New UI DNA-test default selection**: unified the initial and **Recommended** selection across
  `#dna-test`, `#tools/microarray`, and batch analyses to match Classic's recommended set
  (`all`, `23andme_v5`, `23andme_v35`) instead of the earlier Next-only `all` + `myheritage_v2`
  default ([#2201](https://github.com/WGSExtract/wgsextract-cli/issues/2201)).
