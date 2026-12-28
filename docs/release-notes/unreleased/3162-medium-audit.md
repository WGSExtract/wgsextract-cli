## Fixes

- Correct input handling for binary cFASTA ancestry analysis, unindexed cFASTA Y references, hFASTA coverage requests, and incomplete VCF files. Mitochondrial closest-match text is now included in API results.
- Preserve VCF filenames containing commas or semicolons in generated workflow batches, keep prerequisite queries from saving genome settings, and keep benchmarks independent of the configured output folder.
- Fix CPU alignment fallback memory planning, use base ancestry sites when a chip panel has no overlap, and report unavailable gene exports without crashing.
- Clean up annotation and consensus subprocesses after failures, remove temporary Y-STR files after failed reads, and report malformed cache metadata and duplicate reference dictionary contigs.

- Problem reports redact complete batch sample names and input filenames, including batches selected in settings or recorded in run logs. Uncertain batch fields are treated as names rather than omitted.
- Hand-written batch files retain support for spaces after delimiters, short rows, and unused extra columns. Missing or ambiguous key headers now produce a clear usage error.
- New run records retain their working folder so problem reports can find relative batch paths. If a batch file cannot be read, the report and preview warn that its sample names could not be redacted and should be checked before sharing; diagnostic evidence is retained.
- Batch files are limited to 16 MB. Larger files get a usage error when run and the same redaction warning when reported. Single-column VCF batches continue to accept semicolon-separated paths.
