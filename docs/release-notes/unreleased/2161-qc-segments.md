## New

- `qc segments` finds shared autosomal segments in two single-sample VCFs on
  a fixed local SNP panel, following Chromato's documented comparison method.
  Outputs include blocks, segments and totals in physical Mb; unknown sites
  never count as matches or mismatches. This first version is offline and does
  not estimate cM or relationships ([#2161, shared segments](https://github.com/WGSExtract/wgsextract-cli/issues/2161)).
