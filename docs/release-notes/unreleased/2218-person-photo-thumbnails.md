## Changed

- Person photo endpoints (`GET`/`HEAD /v1/library/people/{id}/photo`) now accept
  `?size=64` and `?size=256` to serve size-bounded thumbnails cached in the
  server state directory by photo ETag when Pillow is available, with automatic
  invalidation on photo changes ([#2218, person photo thumbnails](https://github.com/WGSExtract/wgsextract-cli/issues/2218)).
