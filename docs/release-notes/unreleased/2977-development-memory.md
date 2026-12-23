## Changed

- Parallel developer tests choose their default worker count from available memory as well as CPU cores. Certification makes that choice on the machine running the tests. Explicit worker counts still take precedence and warn when the estimated memory is unavailable.

- Cached gene annotations use less memory without changing their records or generated outputs.

## Fixes

- Small reference-workflow tests no longer fail because the developer's process has a lower memory allowance than a whole-genome workflow. The analysis memory requirements are unchanged.
