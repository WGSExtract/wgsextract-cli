## Fixes

- The native daemon now refreshes library entries linked through hidden folders, retries interrupted VCF checks, reports unreadable VCF trailers, and preserves filename version compatibility with Python.
- Job shutdown now cancels runtime startup probes. History pruning no longer reports failed removals as complete or recreates retired records, and preflight and startup migration report subprocess failures correctly.
