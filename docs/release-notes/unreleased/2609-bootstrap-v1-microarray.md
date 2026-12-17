## Changed

- **Reference bootstrap v1.0.2 (major, incompatible).** Run `wgsextract ref
  bootstrap` (Reference page) to update. `microarray` refuses a library
  without bootstrap v1 and says so. The bootstrap now ships:
  - every liftOver chain the tools use: Ensembl's NCBI36, GRCh37 and GRCh38
    chains, which have no use restrictions, with contigs renamed to `chrN`,
    and the T2T consortium's CHM13 v2.0 chains (CC0);
  - prebuilt genome-wide microarray targets for GRCh37, GRCh38 and CHM13
    v2.0 input, in both `chrN` and `N` naming
    (`microarray/all_sites/All_SNPs_<build>_<chr|num>.tab.gz`);
  - chip templates on their native builds. FTDNA v1 and 23andMe v2 are on
    Build 36; 23andMe v2 is rebuilt from openSNP Build 36 files.
    SelfDecode and FTDNA's Y files are on GRCh38.
- `microarray` no longer builds a target or downloads a chain on your
  computer. A GRCh37 run producing GRCh37 kits reads no liftOver chain at all
  ([#2609, missing hg18ToHg19 chain on a GRCh37 run](https://github.com/WGSExtract/wgsextract-cli/issues/2609)).
- UCSC liftOver chains are no longer used or downloaded by `microarray`,
  `microarray liftover`, AADR exports or `data get ybrowse --grch37`. Copies older
  releases saved are ignored.
- `data check microarray-targets` checks the bootstrap's targets instead of building
  them. `--delete` removes targets older releases built.

## Removed

- `--download` from `microarray` and `data check microarray-targets`. The chains
  they fetched now ship with the bootstrap. `microarray liftover` and
  `data get ybrowse --grch37` likewise no longer download a chain.
