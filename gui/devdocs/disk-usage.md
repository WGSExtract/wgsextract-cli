# Disk-usage identities

The shipped app runs its data-source transforms in Go, through the registry in
`daemon/internal/classic/registry.go`. Its disk-usage walker in
`daemon/internal/classic/disk_usage.go` deduplicates hardlinks using
`confined.FileMeta.CompleteID()`. On Windows this includes the full native file
identity, including 128-bit ReFS IDs. Distinct files sharing a legacy 64-bit
index are not treated as hardlinks. When a complete identity is unavailable,
the walker does not use the truncated index as proof that two files are equal.

The Node modules under `gui/examples/WGSExtract/transforms/` are example and
test code, not the app's transform runtime. Their `disk-usage.mjs` helper uses
Node's bigint device and inode values. This avoids JavaScript number rounding
above 2^53, but Node exposes only the legacy 64-bit Windows file index, not a
full 128-bit ReFS ID. This limitation does not affect the shipped app's Go
walker. There is no Node-to-daemon disk-usage bridge or fallback.

The separate build helper `gui/app/scripts/wgsextractd-bin.mjs` also uses bigint
metadata when checking a cached daemon binary's identity. It compares inode,
device, size and modification time; it does not claim to distinguish full
128-bit ReFS IDs.
