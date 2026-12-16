## Changed

- Generated VCF and gVCF files now use the source base name plus a type suffix
  (for example `<stem>_snp.vcf.gz` and `<stem>_snp.indel.cnv.g.vcf.gz`) instead
  of generic names so outputs from different samples and variant types coexist
  cleanly ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- `consensus dfasta` now defaults `--uncalled` to `n` so unread or undetermined
  positions are always written as `N` unless `--uncalled ref` is requested, and
  from a BAM/CRAM reuses or calls a SNP, InDel, and CNV gVCF first
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- `ancestry admixture` now routes BAM/CRAM inputs through
  `snp.indel.cnv.g.vcf` → dFASTA when depth supports diploid calls
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).

## New

- `reads extract --region ymt` now accepts diploid FASTA (`.dfna.gz`) inputs in
  addition to BAM/CRAM, writing Y+MT VCF and mtDNA FASTA outputs for yFull
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).

## Fixes

- `tools needs` now checks reference genome and painting reference prerequisites
  for `ancestry admixture` and `consensus dfasta` so missing references trigger
  the interactive install dialog
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
