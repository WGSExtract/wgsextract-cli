## Fixes

- The native daemon refreshes saved library entries outside the normal scan, retries interrupted VCF checks and unreadable trailers, and preserves filename version compatibility with Python.
- Job shutdown cancels runtime startup probes. History pruning reports removals only after they succeed, and a delayed save no longer recreates removed job records. Preflight and startup migration report subprocess failures correctly.
- On macOS, library suggestion previews report I/O policy failures instead of appearing empty, and job-lease checks no longer mistake an uncertain process lookup for an exited process.
