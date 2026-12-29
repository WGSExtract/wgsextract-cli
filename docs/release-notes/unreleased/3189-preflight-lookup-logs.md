## Fixes

- Unexpected lookup failures now leave a redacted diagnostic in the daemon log. The client still receives only `Lookup failed.` ([#3189, preflight lookup diagnostics](https://github.com/WGSExtract/wgsextract-cli/issues/3189)).
