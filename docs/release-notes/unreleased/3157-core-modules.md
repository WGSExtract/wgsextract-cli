## Fixes

- ACMG SpliceAI data builds now stop and reap the tabix process if compression fails ([#3157, core module fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3157)).

- BGZF detection no longer accepts truncated gzip extra fields.

- Saved command migration preserves the VCF input when a literal option name follows `--`.

- Saved dense-SA list and remove commands no longer retain the build-only thread option.

- Local indexed reads clean up the decompressor if their cancellation watcher cannot start.

- ACMG site extraction no longer blocks when the compressor produces lengthy diagnostics.

- Annotation index validation no longer blocks when tabix produces lengthy diagnostics.

- File metadata is refreshed after same-size replacements that preserve modification time, including replaced indexes.

- BAM metadata uses the binary sequence dictionary when textual sequence headers are absent, avoiding false index mismatches.

- Existing GERP and PhyloP tracks without checksum records must be readable before installation reports success. A missing pyBigWig package is reported without advising replacement of the file.

- gnomAD data builds accept an unknown-length stream only with a matching published checksum or a BGZF end-of-file block. Otherwise they attempt to resume and fail if completion cannot be verified. Resumed streams still require an exact Content-Range; receipts record the actual byte count.

- Variant tables treat nonfinite genotype quality as missing; export warns once with the source filename. Finite qualities retain their existing values. Nonfinite sample depth stays missing rather than being replaced by allele-depth sums or INFO depth.
