## Changed

- Desktop unit tests choose their default parallel worker count from available memory and CPU cores, including Linux container limits. `--test-concurrency` remains an explicit override. Browser-test worker counts and timeouts are unchanged.

## Fixed

- Browser-fake unit tests no longer pick up Node 25's native Web Storage implementation in their child processes.
