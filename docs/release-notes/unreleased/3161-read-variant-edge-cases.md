## Fixes

- FASTQ split and merge accept home-relative inputs and finish cleaning up compressors after a failure. BAM repair and consensus conversion also reap child processes when a run fails.
- VCF repair handles gzip and BGZF input names consistently, rejects malformed column headers, replaces invalid contig lengths, and retains telomeric breakends. Panel selection records a digest of the BED bytes it parsed, and trio filtering removes temporary targets after write failures.
- Alignment inspection recognizes replacement-suffix CSI indexes and ALT contigs regardless of header tag order. Damaged CRAI rows and CRAM end markers no longer produce incomplete counts; optional cache probe failures fall back to fresh inspection. Memory estimates retain known Windows job limits and no longer infer compressed reference lengths from a fixed compression ratio.
- Consensus inspection rejects truncated BFA streams. Comparisons display microarray indel calls without failing, honor the mismatch report limit for RAW inputs, and project indexed and unindexed microarray indel calls identically.
