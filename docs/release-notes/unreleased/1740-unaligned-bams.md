## Changed

- `info` identifies an unaligned BAM (uBAM: no alignments, mates interleaved,
  as GATK's pipelines start from) and says so on its summary: no reference,
  depth, insert size or sex, and `--detailed` counts its reads instead of
  writing a chromosome table. An aligned BAM that isn't coordinate-sorted now
  reads "Name sorted" rather than "Unsorted". The result manifest records
  `sort_order` and `unaligned`
  ([#1740, unaligned BAMs](https://github.com/WGSExtract/wgsextract-cli/pull/1740)).
- `bam unsort` writes a copy sorted by read name (Picard/GATK queryname
  order), so each read's mate sits beside it, instead of only relabelling the
  header unsorted
  ([#1740, unaligned BAMs](https://github.com/WGSExtract/wgsextract-cli/pull/1740)).

- `vcf info` says whether a file is a gVCF or a VCF of calls only, on a
  `File Type` line. It decides from the reference blocks among the first
  records, as the other gVCF-aware commands do, so a VCF genotyped from gVCFs
  no longer reads as one
  ([#1740, VCF indexes and gVCFs](https://github.com/WGSExtract/wgsextract-cli/pull/1740)).

## New

- `vcf bgzf` recompresses a gzip (or uncompressed) VCF, as lab vendors often
  deliver, as BGZF, which most tools need, and indexes it; nothing else in the
  VCF changes, and the input is never overwritten
  ([#1740, VCF indexes and gVCFs](https://github.com/WGSExtract/wgsextract-cli/pull/1740)).
- `vcf index` and `vcf unindex` add or delete a VCF's `.tbi`/`.csi` index, and
  `vcf gvcf-to-vcf` writes a gVCF's variant calls as a regular indexed VCF
  ([#1740, VCF indexes and gVCFs](https://github.com/WGSExtract/wgsextract-cli/pull/1740)).

- `fastq merge` joins a sample's per-lane or per-run FASTQs (as Nucleus
  Genomics delivers), found from any one of them, into one R1/R2 pair or an
  interleaved file; `fastq split` splits a FASTQ by each read's mate, lane or
  run, which disentangles files a vendor merged from different runs. See
  [Merging and splitting FASTQs](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/fastq-merge-split.md)
  ([#1740, FASTQ merge and split](https://github.com/WGSExtract/wgsextract-cli/pull/1740)).

## Fixes

- `bam sort`, `bam index`, `bam unsort`, `bam to-ubam` and the coverage
  commands refuse an unaligned BAM, which has no coordinates, instead of
  writing a meaningless result. `realign` aligns one, but asks for `--ref`
  rather than guessing a reference and indexing it
  ([#1740, unaligned BAMs](https://github.com/WGSExtract/wgsextract-cli/pull/1740)).
