## Fixes

- QC now rejects missing fastp outputs, invalid Granite reports and failed diploid-record probes rather than reporting success. QC and repair error paths release pipes and read bounded diagnostic output.
- Abbreviated `--config` overrides now load the selected configuration at startup. Next-step commands use shell-aware quoting, including literal PowerShell paths.
- In-process CLI calls stop their parent monitor when the command ends and release the log collector if dispatch setup fails. Server shutdown preserves replacement discovery files containing non-object JSON.
- Cohort relatedness tables with missing row fields now report a validation error instead of an internal exception.
- Daemon JSON commands report output-write failures, and failed port or MCP discovery publication removes temporary files.
