## Fixes

- Microarray exports handle large RAW files, malformed positions, padded Illumina manifest headers, and overlapping gVCF records. Reused outputs regenerate when their sidecars are damaged, and concurrent saves use separate temporary files.
- The Python API rejects empty ancestry inputs, invalid probability and confidence thresholds, and conflicting issue-report selectors. Configuration errors return a failed result when requested.
- Issue reports handle malformed run metadata and optional package metadata without internal errors. Malformed batch CSV files produce a diagnostic without including their contents.
- MCP respects event-stream quality preferences, preserves session activity timestamps, and selects regular report files. Expired login-failure histories are reclaimed.
- The installer bounds stalled downloads and resolves relative Pixi executable paths before changing folders.


- Correct input handling for binary cFASTA ancestry analysis, unindexed cFASTA Y references, hFASTA coverage requests, and incomplete VCF files. Mitochondrial closest-match text is now included in API results.
- Preserve VCF filenames containing commas or semicolons in generated workflow batches, keep prerequisite queries from saving genome settings, and keep benchmarks independent of the configured output folder.
- Fix CPU alignment fallback memory planning, use base ancestry sites when a chip panel has no overlap, and report unavailable gene exports without crashing.
- Clean up annotation and consensus subprocesses after failures, remove temporary Y-STR files after failed reads, and report malformed cache metadata and duplicate reference dictionary contigs.

- Problem reports redact complete batch sample names and input filenames, including batches selected in settings or recorded in run logs. Uncertain batch fields are treated as names rather than omitted.
- Hand-written batch files retain support for spaces after delimiters, short rows, and unused extra columns. Single-column sample names and alignment paths retain quoted commas and literal semicolons. Missing or ambiguous key headers now produce a clear usage error.
- New run records retain their working folder so problem reports can find relative batch paths. If a batch file cannot be read, the report and preview warn that its sample names could not be redacted and should be checked before sharing; diagnostic evidence is retained.
- Batch files are limited to 16 MB. Larger files get a usage error when run and the same redaction warning when reported. Single-column VCF batches continue to accept semicolon-separated paths.
