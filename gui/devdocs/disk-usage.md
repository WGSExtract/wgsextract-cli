# Node disk-usage identities

The shipped Go transforms already use native full file identities. The Node
transforms use the same walker on Windows through the offline daemon command:

```text
wgsextractd disk-usage
```

Stdin contains one JSON object with `root` and optional `excludePaths`. Stdout
contains `bytes` and `hardlinkSizes`, an object whose keys are decimal
`volume:fileID` strings and whose values are bytes counted for each multiply
linked file. The IDs never pass through a JavaScript number. The command runs
once per root, not once per file, and starts no server or network connection.
Node resolves root symlinks and exclusions before passing them to the walker.
The walker skips descendant links, bounds traversal, and reports incomplete
walks or unavailable full hardlink identities as command failures. Missing roots
return zero.

`recursiveDirectoryUsage` returns `{ bytes, identity }`. On Windows, `identity`
is `full` after a successful native query. The binary is selected by the existing
`WGSEXTRACTD_BIN` override or `wgsextractd` on PATH. If it cannot launch, exits
unsuccessfully, or returns invalid data, the Node bigint walker supplies the
previous display behavior, logs one warning for that root, and returns
`identity: "legacy"`. This fallback may undercount distinct ReFS files that
share a legacy index. Native and legacy identities use separate namespaces;
a refresh which mixes them may count a hardlink again across roots. Neither
case is used as proof of object identity for mutations.

`recursiveDirectoryBytes` remains the numeric entry point for existing library
transforms. Unix keeps its bigint walker unchanged. There is no persistent
schema or new binary, and no native dependency is installed automatically.
