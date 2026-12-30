# Library removal on ReFS

ReFS can give two files the same 64-bit Windows index. A path and that index,
including a match on size and times, cannot establish that the file is the one
reviewed. A partial match can still **protect** a lab file or shared index.

| Boundary | Reading older data and saving changes |
| --- | --- |
| Library scan cache (`FileStamp`) | Keep old `dev` and `ino` integers readable without floating-point conversion. Use `ino128` when present. A live full ID must agree with a separately saved full ID before reusing that identity. A short-only record cannot supply that proof. A fresh scan can record a new observation, not backfill the previous one. |
| `genome-config.toml`, `wgsextract.sample.toml`, `library.json` | No new schema. The documents describe paths, facts and ownership, not proof of the current file's identity. Check the complete stamp from the confined read under the writer lock. Keep the registry revision check. |
| Library version and removable-output confirmation | These are opaque hashes, not saved file IDs. Keep signed five-integer hash input for POSIX and NTFS. Use the exact full ID for ReFS, including sidecars. An old short-only confirmation requires a refresh and new review. |
| Optional `file_stamps` request field | Keep the signed five-integer format. A submitted short stamp cannot authorize a wide ID. Refresh and submit the newly reviewed version instead. No 128-bit number passes through JavaScript. |

The first scan discovers the locks, not permission to delete. The second scan
runs under the settings, policy, inventory and metadata locks. A changed set
of inputs, missing identity or failed preflight stops the removal. Windows
checks the final file identity on the handle used for deletion.

After the first unlink, cancellation stops further unlinks but does not cancel
cleanup of completed paths. Partial removal leaves the person in the Library.
A failure after deletion reports completed paths and requires a refresh, not a
replay. The separate file replacements are not a crash-atomic transaction;
process failure or an editor ignoring the shared locks can still interrupt it.
