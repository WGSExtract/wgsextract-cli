## Fixes

- `tools list` and `tools check` no longer show startup diagnostics as tool
  versions, including Spectre's first-run font-cache message. If a probe has
  no recognizable version, the table omits the version without running extra probes
  ([#2969, tool version text](https://github.com/WGSExtract/wgsextract-cli/issues/2969)).
