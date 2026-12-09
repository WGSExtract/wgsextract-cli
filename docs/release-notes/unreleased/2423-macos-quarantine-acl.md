## Fixes

- On macOS, output deletion now treats unfamiliar permissions on an existing
  quarantine folder as unsafe. If the folder is writable by other users, the
  error asks you to wait for other deletions to finish and retry instead of
  suggesting that you delete the quarantine
  ([#2423, quarantine ACL checks](https://github.com/WGSExtract/wgsextract-cli/issues/2423)).
