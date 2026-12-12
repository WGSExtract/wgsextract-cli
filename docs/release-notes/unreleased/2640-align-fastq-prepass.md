## Changed

- `reads align` now validates FASTQ structure, compression readability, and
  paired read-name synchronization over a bounded prefix (up to 4,096 records
  or 8 MiB decoded per file) instead of scanning entire whole-genome FASTQ
  files line by line in Python before launching the aligner, and threads
  `samtools view -@` when verifying exact primary read counts
  ([#2640, reads align FASTQ pre-pass and primary read count](https://github.com/WGSExtract/wgsextract-cli/issues/2640)).
