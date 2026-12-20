## Changed

- Renamed `dFASTA` / diploid FASTA (`.dfna`) to `cFASTA` / consensus FASTA (`.cfa`),
  added `=` as the insertion-anchored deletion symbol and binary `.bfa` support, and
  omitted missing, empty, or female-Y contigs from generated cFASTA files
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Placed user-readable reports and result cards (`*.card.html`, VariantQC, FastQC,
  fastp, MultiQC, PharmCAT, comparison and personal reports) under `WGSEv6/reports/`,
  and moved `.wgse_publish-*.guard` lock files into `manifests/`
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Updated `vcf merge` default output naming to combine shared sample prefixes and
  variant-type tokens from all inputs, and updated `reads extract --region ymt` from
  cFASTA or gVCF to write an indexed haploid Y + mtDNA cFASTA
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).

## New

- Added vectorized `.bfa` comparison and GEDMatch-style shared segment matching
  (`>= 1 cM` IBD1/IBD2) with chromosome painter visualization, table, and CSV export,
  plus unified cFASTA/RAW comparison
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Added `vcf repair --source delly` to fix Delly `FORMAT/RDCN` Integer headers
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).

## Fixes

- Overwrote reference `N`s on boundary insertions instead of dropping them or emitting
  lowercase `n`, and included `<chrom>:<pos>` in cFASTA conversion warnings
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Fixed Delly SV/CNV calling when input or output paths contain spaces, repaired Delly
  `FORMAT/RDCN` Integer headers automatically during calling and `vcf merge`, and
  stopped warning when writing outputs inside `WGSEv6/`
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
