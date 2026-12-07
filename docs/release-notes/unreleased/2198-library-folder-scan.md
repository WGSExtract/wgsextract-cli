## New

- The local HTTP server adds a loopback-only `POST /v1/library/folder-scan`
  that recursively scans an allowed browse root into grouped person and file
  proposals without reading online-only files; `POST /v1/library/scan` stays
  the My Genomes layout-aware scan
  ([#2198](https://github.com/WGSExtract/wgsextract-cli/issues/2198)).
