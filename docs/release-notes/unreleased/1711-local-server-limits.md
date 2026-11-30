## Fixes

- The local HTTP and MCP servers now reject ambiguous request headers and bound
  job streams, file reads, and variant scans. Reruns take no request body, and
  server-side `sign create` refuses files that resolve outside the allowed folders
  ([#1711, local server hardening](https://github.com/WGSExtract/wgsextract-cli/issues/1711)).
  Update the desktop app along with the CLI server for remote viewer ranges
  larger than 64 MiB.
