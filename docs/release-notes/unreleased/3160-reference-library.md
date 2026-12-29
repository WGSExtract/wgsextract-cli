## Fixes

- Reference lookup now handles `.bgz` FASTA descriptions and dictionary names, keeps existing `.bgz` dictionaries and N-count sidecars readable, skips directories and damaged dictionary files, and uses the catalog belonging to the configured reference library.
- Reference matching respects quoted VCF header fields and all known record contigs. Microarray installation no longer marks incomplete packs as complete.
- FTP connection deadlines and cancellation cover DNS waits, and cancelled connections close their sockets. Malformed bootstrap manifests and download-size headers no longer interrupt reference checks.
