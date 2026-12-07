## Changed

- Sidebar, library table, and person header avatars now request size-bounded
  thumbnails (`64` px and `256` px) and downscale oversized photos once in the
  browser when server-side thumbnail encoding is unavailable, avoiding holding
  full-size originals in memory ([#2218, person photo thumbnails](https://github.com/WGSExtract/wgsextract-cli/issues/2218)).
