## Fixes

- Maintainer reference builds now retry incomplete ancestry fits, count only samples used in regional fits, verify downloaded ClinVar bytes against their recorded checksum, and create new Y-STR panel output directories.
- Build and benchmark scripts now report worktree cleanup and release lookup failures, retry timed-out Y-STR downloads, and reject stale comparison directories. Interrupted wheel builds remove temporary archives, and failed release bumps restore desktop pins.
- Mockup previews skip branches without an index and stream archive contents instead of buffering unpublished files. Site builds detect generated page-index collisions.
