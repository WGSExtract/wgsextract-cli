## Changed

- `wgsextract serve` now launches the native Go `wgsextractd` daemon directly for
  both loopback HTTP/JSON (`/v1/*`) and streamable HTTP MCP (`/mcp`), with
  automatic binary discovery via the active Python environment, `PATH`, or a
  built `daemon/` checkout binary
  ([#2659, Go daemon cutover](https://github.com/WGSExtract/wgsextract-cli/issues/2659)).

## Removed

- Removed the legacy Python HTTP/SSE/Jobs/Library/MCP server runtime and the
  transitional `wgsextract serve --engine` flag and stdio MCP transport
  ([#2659, Go daemon cutover](https://github.com/WGSExtract/wgsextract-cli/issues/2659)).
