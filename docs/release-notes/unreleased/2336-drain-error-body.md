## Fixes

- `wgsextract serve` now drains small unread request bodies before closing the
  connection on early error responses, avoiding Windows connection resets
  (`WinError 10053`) before clients read the error
  ([#2336](https://github.com/WGSExtract/wgsextract-cli/issues/2336)).
