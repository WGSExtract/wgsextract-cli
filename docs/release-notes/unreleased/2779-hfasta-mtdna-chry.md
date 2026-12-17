## New

- Added `wgsextract consensus hfasta` (`api.consensus.hfasta`) to build
  indexed single-contig guaranteed-haploid consensus FASTA files
  (`.hfna` / `.hfna.gz` + `.fai` / `.gzi`) for `chrM` (`--target mt`) and
  `chrY` (`--target y`) from BAM/CRAM alignments, gVCF/VCF/BCF, or `.dfna`
  inputs, preserving insertions and deletions without diploid IUPAC ambiguity
  overhead and warning when `chrY` is requested on a female sample
  ([#2779, hFASTA format for mtDNA and chrY](https://github.com/WGSExtract/wgsextract-cli/issues/2779)).
- Extended `wgsextract inspect` and the library scanner to recognize `.hfna` /
  `.hfna.gz` / `.hfna.bgz` files as `hFASTA`, reporting haploid consensus
  metadata, contig(s), build, length, N-count / callability, and `.fai`/`.gzi`
  index readiness
  ([#2779, hFASTA format for mtDNA and chrY](https://github.com/WGSExtract/wgsextract-cli/issues/2779)).
