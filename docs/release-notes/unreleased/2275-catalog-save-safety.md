## Fixes

- `mygenomes add`, `set`, `remove --file`, a folder import and a finished
  run's library update now refuse to save a `genome-config.toml` holding a
  record they can't read, instead of silently dropping it, so
  `mygenomes remove --delete-outputs` keeps refusing for that person. Two
  saves of one catalog at once, from the command line or the app, no longer
  lose either edit: the second is refused and asks you to try again. The
  file staged while saving is never readable by more users than the catalog
  itself
  ([#2275, library output deletion edge cases](https://github.com/WGSExtract/wgsextract-cli/issues/2275)).
