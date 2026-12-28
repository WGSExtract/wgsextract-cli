## Fixes

- The daemon retries saving finished jobs before shutdown and reports failures.
  Browser saves no longer risk replacing files another program just created.
  Choose a folder that allows hard links for browser saves.
- Remote sessions stop streaming if the session list becomes unreadable.
  Remote results show folder names without their parent paths. The library
  now reports unreadable visibility settings and rechecks linked files.
- Editing a sample in an older workspace no longer restores outdated genome
  builds. If a catalog update fails, the library remembers removed people.
- `wgsextractd test-bundle` now requires separate report and log files.
  Copying scripts leaves linked files' permissions alone. If settings migration
  fails, the original settings stay in place
  ([#3146, daemon fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3146)).
