## Changed

- BAM↔CRAM conversion and lossless verification now avoid redundant full-file
  SHA-256 passes, use multi-threaded `samtools checksum -OO` with ordered 16-bit
  flag verification (falling back to the Python canonical decoder on samtools
  older than 1.22), write `.crai` indexes inline with container sort-order
  validation, and pass threads to alignment indexers
  ([#2641](https://github.com/WGSExtract/wgsextract-cli/issues/2641)).
- Server conversion receipts (`result.details.conversion`) now record fast
  `wgse-fp1` fingerprints and file stat metadata (including Windows file change
  time when available) instead of whole-file `sha256` digests; lossless
  verification (`result.details.verification`) computes and records full-file
  `sha256` digests in-stream alongside the alignment checksum pass.
