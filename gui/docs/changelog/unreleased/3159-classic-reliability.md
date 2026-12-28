## Fixed

- Classic finishes switching bundles even when browser storage is full.
- Quiet actions now honor Force Run Again. Failed state saves after successful
  actions are reported in Jobs without retrying the save.
- Classic keeps live terminal output bounded even when commands print no line breaks.
- Packaged bundles retain filenames containing accented characters, quotes, or
  leading or trailing spaces.
- Desktop shutdown bounds requests to an unresponsive local server, and Windows
  retains UNC share roots when launching the server.
- The viewer on a file’s page in the new interface shows missing resources as
  readable notices rather than inactive install buttons. Classic viewers recover
  when an install request is not accepted.
- Classic restores terminal output only for the same bundle and workspace.
  Older session logs without a workspace identity are discarded.
