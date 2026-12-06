## New

- `vcf sort` coordinate-sorts a plain, gzip, BGZF, or BCF variant file with
  `bcftools sort` using bounded memory and temporary storage, writes a new
  BGZF-compressed VCF with its `.tbi`/`.csi` index without modifying the input,
  and supports `--new-copy` for safe beside-the-original Library repairs
  ([#2176, VCF sort operation](https://github.com/WGSExtract/wgsextract-cli/issues/2176)).
