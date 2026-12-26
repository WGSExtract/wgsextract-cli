## Fixes

- `reads sort` now reduces its automatic memory budget when other programs
  are using RAM. It may write more temporary files, but the sorted records
  stay the same. An explicit memory setting is unaffected by the new limit.
