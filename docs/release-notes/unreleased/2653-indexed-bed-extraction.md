## Fixes

- `reads extract --region FILE.bed` and `reads subset --wes` now pass
  `samtools view -M` when the input BAM or CRAM is indexed and the BED file
  contains intervals, seeking directly through the index instead of scanning
  the entire alignment linearly ([#2653, indexed BED extraction](https://github.com/WGSExtract/wgsextract-cli/issues/2653)).
