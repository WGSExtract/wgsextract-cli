## Changed

- HTTP download requests now use `POST /v1/ref/downloads` for catalog reference
  genomes (`kind: reference`) and `POST /v1/data/downloads` for datasets,
  examples and analysis downloads. The old `/v1/downloads` path is removed,
  without an alias or redirect. The experimental
  `wgsextract.server.responses/1` download disclosure and job response bodies
  are unchanged. Each new endpoint rejects download kinds belonging to the
  other endpoint and names the correct path in its error.
