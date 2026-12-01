## Fixes

- On Linux and macOS, shutting down the CLI now stops managed tools that
  started a new session and outlived their launcher, as long as they retain
  the inherited process ownership marker.
