## Fixes

- The Windows ARM64 candidate recipes now handle the Windows NUL device when
  discarding singleton reads. Disk-file write and close errors still fail the run.
  Updated candidate binaries require qualification before use.
