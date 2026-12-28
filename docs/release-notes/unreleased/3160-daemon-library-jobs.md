## Fixes

- The native daemon refreshes saved library entries outside the normal scan, and preserves filename version compatibility with Python. Incomplete VCF checks and failed saved-file reads are retried on the next scan instead of being retained as file problems or missing entries. Unverified results are not saved to the disk cache.
- Job shutdown cancels runtime startup probes. History pruning reports removals only after they succeed, and a delayed save no longer recreates removed job records. Preflight and startup migration report subprocess failures correctly.
- On macOS, library suggestion previews report I/O policy failures instead of appearing empty, and job-lease checks no longer mistake an uncertain process lookup for an exited process.
