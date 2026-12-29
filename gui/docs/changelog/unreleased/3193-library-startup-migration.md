## Fixed

- Library startup migration now leaves cloud-only source folders offline and
  keeps legacy records for retry when a folder cannot be read. Blocked migrations
  log the affected folder and reason instead of stopping silently.
- Choosing a microarray file with invalid gzip content reports unsupported content
  instead of asking you to choose the same file again.
