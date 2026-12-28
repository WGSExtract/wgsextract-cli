## Fixes

- Install Lab now rejects incomplete control evidence and failed guest launches, preserves POSIX and Windows workload evidence, and cleans up failed image preparation. Its Windows runner rejects unsupported install-directory and upgrade-source options instead of ignoring them.
- Maintainer data builders no longer cache unverified downloads or lose valid catalogue records to local write failures or text matching.
