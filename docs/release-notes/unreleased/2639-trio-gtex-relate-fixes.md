## Fixes

- `vcf trio` now keeps hemizygous male X-linked de novo and recessive calls in
  VCF mode, and retains female X-linked recessive and compound-heterozygous
  calls inherited from a hemizygous father in both VCF and alignment modes
  ([#2639](https://github.com/WGSExtract/wgsextract-cli/issues/2639)).
- `annotate gtex` now normalizes each ALT allele to its minimal representation
  (and left-aligns indels when an indexed GRCh38 reference FASTA is available)
  so multiallelic-padded SNPs and unnormalized indels match GTEx eQTL entries
  ([#2639](https://github.com/WGSExtract/wgsextract-cli/issues/2639)).
- `ancestry relate` no longer turns `DP=1` heterozygous (`0/1`) VCF genotypes
  into homozygous reference (`0/0:0,0`) calls
  ([#2639](https://github.com/WGSExtract/wgsextract-cli/issues/2639)).
- `health acmg` now passes classified contigs to `bcftools annotate` through a
  regions file so contig names containing `:` (such as `HLA-*`) do not break
  when uncovered contigs are skipped; `ancestry admixture` rejects multi-sample
  BAM/CRAM inputs instead of concatenating sample depths; `health repeats`
  treats missing `FORMAT/DP=.` values from LongTR as `0.0` coverage; and
  parallel small-variant batch splitting streams compressed per-contig VCFs
  without buffering an entire batch in memory
  ([#2639](https://github.com/WGSExtract/wgsextract-cli/issues/2639)).
