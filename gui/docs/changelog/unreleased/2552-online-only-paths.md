## Security

- Online-only job approvals no longer carry over to a different file through
  a directory symlink and a `..` path component. Use the file's direct path
  without `..` when creating or rerunning a job
  ([#2552, online-only approval paths](https://github.com/WGSExtract/wgsextract-cli/issues/2552)).
