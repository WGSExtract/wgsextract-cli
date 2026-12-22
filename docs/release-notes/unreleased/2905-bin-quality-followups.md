## Fixes

- `reads bin-quality` preserves float auxiliary tags byte for byte in BAM and
  CRAM using optional pysam on macOS/Linux. Installations without pysam still
  refuse these inputs rather than round their tags. Inputs without float tags
  retain the faster SAM-text rewrite. Unaligned BAM and CRAM files without
  reference-sequence headers are supported, including PacBio HiFi and Dorado
  reads with float tags. If a float tag is found after sampling, the rewrite
  restarts only after the previous writer has exited.
- `reads bin-quality` moves completed outputs into place without a second copy
  on drives without hard links. Paired-output rollback retains files replaced
  by another writer, including replacements made during publication, except on
  FAT/exFAT: those filesystems can reuse file IDs even while a file is held open,
  so rollback can mistake a replacement for this run's output and remove it.
  FASTQ archive and restore have the same protection and limitation. On Unix
  filesystems without exclusive rename, the existing lock-and-check race
  limitation still applies to unrelated writers.
