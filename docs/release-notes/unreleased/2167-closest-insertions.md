## Fixes

- `lineage mt --closest` on a BAM or CRAM no longer counts insertions, such as
  309.1C and 315.1C, as differences: its heteroplasmy caller doesn't look for them, so
  a published mitogenome that has one could rank below a more distant one. The
  result lists the indels left out
  ([#2167, closest published mitogenomes](https://github.com/WGSExtract/wgsextract-cli/issues/2167)).
