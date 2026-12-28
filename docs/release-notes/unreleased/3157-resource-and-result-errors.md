## Fixes

- Handle incomplete reference data, malformed panel and resource metadata, and interrupted remote index downloads without unexpected errors. Resource imports now keep their source digest consistent with the installed data.
- Avoid conflicting ownership of concurrently created output folders, preserve published results when old result cards cannot be removed, and record remote input identities in the additive optional `remote_identity` file-record field of `wgsextract.result/1`, keeping `fingerprint` null for remote files.
- Bound optional output probes, reject non-finite score totals, and omit infinite metrics from MultiQC exports ([#3157](https://github.com/WGSExtract/wgsextract-cli/issues/3157)).
