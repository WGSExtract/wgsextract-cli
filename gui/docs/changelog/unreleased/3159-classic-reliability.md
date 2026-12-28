## Fixed

- Classic finishes switching bundles even when browser storage is full.
- Quiet actions now honor Force Run Again. Failed state saves after successful
  actions are no longer retried as stream failures.
- Classic keeps live terminal output bounded even when commands print no line breaks.
- Packaged bundles retain filenames containing accented characters, quotes or spaces.
- Desktop development and verification scripts clean up failed daemon starts and
  clear shutdown timers when the daemon exits.
- Icon maps read standard TOML string escapes correctly. Truncated JSON comments
  are reported as parse errors rather than silently ignored.
- Desktop shutdown bounds requests to an unresponsive local server, and Windows
  retains UNC share roots when launching the server.
- Scoped genome viewers show missing resources as notices rather than inactive
  install buttons. Classic viewers recover when an install request is not accepted.
- Classic restores terminal output only for the same bundle and workspace.
  Older session logs without a workspace identity are discarded.
- Screenshot and viewer verification scripts release resources on failure,
  use the generated reference tables, and check the job's reported result.
