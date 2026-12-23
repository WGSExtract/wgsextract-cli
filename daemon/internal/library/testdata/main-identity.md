# File identity fixtures

Generated in a detached worktree of `main` at `0fef5b77d11163348a72257e674d702c3dde1e9d`, before `FileStamp` had full-width fields. The inputs are synthetic. The NTFS volume and index both have bit 63 set.

- `main-variant-verdicts.json`: call `server.library_variant_facts._key` with the resolved Windows and POSIX paths and stamp tuples in `test_2992_main_verdict_keys`. That test regenerates all four keys on every platform.
- `main-sorted-copy.json`: in a Go test in package `library`, use the `FileStamp` in `mainNTFSStamp` for `calls.vcf`. Increment `Ino` by one for `calls_sorted.vcf.gz` and by two for its `.csi`. Marshal a map from each name to `stamp.PythonTuple()` with `json.MarshalIndent`. This is the signed wire format used by `SortedVCFStamps` on that revision.
- `main-cache.json`: pass a `diskScanCachePayload` with `Version: diskCacheSchemaVersion` to `marshalBoundedDiskCache` in the same Go test. Use those source and copy stamps for the fingerprint (`main-fingerprint`), VCF order (`unsorted`) and copy comparison (`same: true`). `TestMainNTFSDiskCache` loads the result through the service startup path.
