## Fixes

- Microarray exports handle large RAW files, malformed positions, padded Illumina manifest headers, and overlapping gVCF records. Reused outputs regenerate when their sidecars are damaged, and concurrent saves use separate temporary files.
- The Python API rejects empty ancestry inputs, invalid probability and confidence thresholds, and conflicting issue-report selectors. Configuration errors return a failed result when requested.
- Issue reports handle malformed run metadata and optional package metadata without internal errors. Malformed batch CSV files produce a diagnostic without including their contents.
- MCP respects event-stream quality preferences, preserves session activity timestamps, and selects regular report files. Expired login-failure histories are reclaimed.
- Native Classic reference rows include Yleaf and Haplogrep packs and available pack updates. Exact-budget disk measurements are no longer marked incomplete.
- The installer bounds stalled downloads and resolves relative Pixi executable paths before changing folders.
