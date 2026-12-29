## Changed

- `library list` and `library show` explain the selected read set when other usable sets are available, including how to choose another. `reads align` and `qc fastp` with `--genome` include these explanations in run warnings. Read problems stay attached to their library entry without blocking unrelated files ([#3170, read selection explanations](https://github.com/WGSExtract/wgsextract-cli/issues/3170)).
