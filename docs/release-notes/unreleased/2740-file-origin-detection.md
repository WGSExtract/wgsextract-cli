## New

- `inspect` (fast and detailed, across BAM/CRAM, FASTQ, and VCF/gVCF/BCF) now records structured
  `file_origin` metadata in their result details—covering sequencing lab/center
  (`@RG CN:` or unambiguous provider tags, with explicit provenance), sequencer /
  machine (`@RG PM:` or read-name detection), platform (`@RG PL:`), aligner
  (`@PG`) or variant caller (`##DRAGENCommandLine`, `##DeepVariant_version`,
  `##GATKCommandLine`, `##Clair3`, `##bcftools_*`, `##source`), flowcell, run
  date, sample ID, and read layout ([#2740, file lab and sequencer detection](https://github.com/WGSExtract/wgsextract-cli/issues/2740)).
