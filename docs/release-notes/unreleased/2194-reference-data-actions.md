## New

- `ref clinvar`, `ref revel`, `ref gnomad`, `ref cadd`, `ref gerp` and
  `ref phylop` now support `--delete` to remove installed annotation files
  (build-scoped for CADD, GERP and PhyloP), and `ref status --verify-resource`
  now verifies all 9 annotation databases, Ancestral Roots and the reference
  library bootstrap offline ([#2194, Reference data actions](https://github.com/WGSExtract/wgsextract-cli/issues/2194)).
- Scoped server download plans (`POST /v1/downloads`) now cover ClinVar, REVEL,
  gnomAD (2.1.1 and 4.1), CADD, GERP, PhyloP, SpliceAI, AlphaMissense,
  PharmGKB, Ancestral Roots and the reference library bootstrap without
  modifying `config.toml` during server jobs ([#2194](https://github.com/WGSExtract/wgsextract-cli/issues/2194)).
