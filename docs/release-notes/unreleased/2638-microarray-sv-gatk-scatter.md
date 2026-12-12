## Fixes

- `microarray` with `--indel-manifest` on VCF and gVCF inputs now splits and
  normalizes multiallelic indels without dropping padded alleles, and calls
  homozygous-reference records with `.`, `<NON_REF>`, or `<*>` ALT alleles
  (including covering gVCF reference blocks) instead of emitting no-calls
  ([#2638](https://github.com/WGSExtract/wgsextract-cli/issues/2638)).
- `call small --caller gatk --scatter` now clips each shard to its owned
  coordinate range before gathering with `bcftools concat` so boundary-spanning
  indels are neither duplicated nor emitted out of order
  ([#2638](https://github.com/WGSExtract/wgsextract-cli/issues/2638)).
