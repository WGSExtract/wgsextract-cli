## Fixes

- `tools list` and `tools check` no longer show startup diagnostics as tool
  versions, including Spectre's first-run font-cache message. If a probe has
  no recognizable version, tool tables and readiness output omit the version
  without running extra probes. Benchmark and issue reports distinguish an
  unreported version from a missing tool, and run logs leave that version empty
  ([#2969, tool version text](https://github.com/WGSExtract/wgsextract-cli/issues/2969)).
