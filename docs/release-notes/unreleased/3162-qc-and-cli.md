## Fixes

- QC now rejects missing fastp outputs, invalid Granite reports and failed diploid-record probes rather than reporting success. QC pipeline failures release their pipes, and repair and bin-quality error reporting reads only a bounded stderr suffix.
- Filenames containing non-UTF-8 bytes or line breaks no longer cause successful fastp runs to be discarded.
- Abbreviated `--config` overrides now load the selected configuration at startup. Next-step commands use shell-aware quoting, including literal PowerShell paths, and omit hints that cannot preserve the arguments.
- In-process CLI calls stop their parent monitor when the command ends and release the log collector if dispatch setup fails. Server shutdown preserves replacement discovery files containing non-object JSON.
- Cohort relatedness tables with missing row fields now report a validation error instead of an internal exception.
- Daemon JSON commands report output-write failures, and failed port or MCP discovery publication removes temporary files.
