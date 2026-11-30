## New

- `info chip --detailed` summarizes consumer microarray RAW files with MD5
  digest, vendor/chip detection, formatting and coordinate-order checks,
  per-chromosome call/no-call/zygosity/ploidy metrics, fully-reference /
  half-variant / fully-variant percentages (backed by packaged offline GRCh37
  and GRCh38 reference-base tables with indexed local FASTA fallback), and an
  allele breakdown (percentages >= 1%, exact counts < 1%), written to both a
  styled Result Card and `<stem>_raw_info.html`
  ([#1822, microarray RAW Detailed Info](https://github.com/WGSExtract/wgsextract-cli/pull/1822)).
