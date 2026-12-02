## Fixes

- MCP over HTTP returns a readable error instead of resetting the connection
  when it rejects a POST with a body in flight, including malformed headers
  ([#1961, MCP HTTP connection reset](https://github.com/WGSExtract/wgsextract-cli/issues/1961)).
