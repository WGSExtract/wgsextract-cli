## New

- The local HTTP server now exposes loopback-only library metadata endpoints
  (`first_tested` on `POST /v1/library/people/{id}`,
  `POST /v1/library/people/{id}/primary`, `POST /v1/library/files/origin`,
  `POST /v1/library/files/visibility`,
  `GET /v1/library/people/{id}/removable-outputs`, and optional confirmed
  generated-output deletion on `POST /v1/library/people/{id}/remove` gated by
  `--allow-destructive`), reusing `mygenomes` metadata logic while protecting
  lab files and refusing symlinks or paths outside allowed roots
  ([#2199](https://github.com/WGSExtract/wgsextract-cli/issues/2199)).
