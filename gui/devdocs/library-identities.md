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

The first scan discovers ownership, including catalogs in the enclosing folders
of external outputs when only My Genomes is scanned. A preview covers the whole
person even when the user selects a subset. The second scan runs with the
registry and participating catalogs locked in normalized path order. These
include records for the selected outputs, candidate indexes and aliases, and
the person catalog when removing the person. Keep the locks through persistence.
The CLI and app both use `.genome-config.toml.lock` for a catalog save.
On macOS, folder spellings share a lock only if the open folders have the same
complete identity and the filenames match. This keeps distinct folders on
case-sensitive volumes separate. Before unlinking anything, the app checks
that writers sharing a lock agree on which records each unlink removes and
what the resulting catalog would contain. It saves that cleanup once and
shares the new stamp before saving any separate person removal. A catalog
listing a hard link to a selected file still needs a lock; removal stops if
its folder cannot accept one.

Removal uses the active folder permissions under the server and Library policy
locks. In the same app, workspace and My Genomes moves wait for output
removal to finish, including cleanup. Output removal cannot start during a
move or use a Library service replaced by a move, even a failed one.
Removal does not write or lock `config.toml` or sample facts. The app's
sample-facts writer uses `.wgsextract.sample.toml.lock` and the CLI uses
`.wgsextract.sample.toml.guard`. Those locks do not exclude one another.

Before each unlink the app rereads all observed catalogs, checks for new
catalogs in enclosing folders and rechecks lab aliases recorded in catalogs.
The cost grows with both the catalog data and the number of unlinks. It has
not been measured on large libraries. Unrelated folders need no write access.

Another app or the CLI can still add a claim after the last check or create
an unobserved catalog outside the output ancestors. This is a known limit:
the app does not serialize all writers across processes. Job workers also
save catalogs in a separate process, outside the Library lock.

The late alias check does not cover a lab path recorded only in `library.json`
that someone relinks to the output during removal. Windows checks the final
file identity on the deletion handle without reading the output. POSIX checks
the name immediately before unlinking it, leaving a short interval for
replacement.

After the first unlink, cancellation stops further unlinks but does not cancel
cleanup of completed paths. Partial removal leaves the person in the Library.
Rollback gets its own time limit; the final refresh uses the request context.
A failure after deletion reports completed paths and requires a refresh, not a
replay. The separate file replacements are not a crash-atomic transaction;
process failure or an editor ignoring the shared locks can still interrupt it.
