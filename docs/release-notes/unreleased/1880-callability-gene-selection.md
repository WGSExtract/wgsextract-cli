## New

- `vcf callability` accepts `--genes`, `--gene-file`, and `--panel`. For
  GRCh38 genes outside the bundled ACMG lists, it uses the MANE Select exon
  model in your reference library. If the model is missing, use `--download`
  to fetch it ([#1880, callability gene selection](https://github.com/WGSExtract/wgsextract-cli/issues/1880)).
