## Fixes

- `mygenomes set` now saves a person's `genome-config.toml` once, with all
  the changes asked for, so an app save can no longer be overwritten or
  leave the command half done. When it changes several Microarray Singlets
  testers and the app saved one meanwhile, the error names the testers
  already saved. `mygenomes add`, which saves a new person's
  `genome-config.toml` twice, now refuses the second save when the app saved
  it in between, instead of overwriting the app's change, and the error
  names the people it already made or updated. `examples
  download` run again keeps the person and file records My Genomes saved in
  the example's `genome-config.toml` and any input chosen by hand, and
  saves it with the same lock and change check as other catalog saves. A
  save lock held by another computer or container that shares this
  computer's name and library, but not its process IDs, is no longer taken
  from it. On Linux, save locks now record the machine ID, so a lock left
  before a restart is still cleared. Windows and macOS leave a lock written
  from WSL or Linux in place, and say to delete it if no run is using it
  ([#2335, catalog save follow-ups](https://github.com/WGSExtract/wgsextract-cli/issues/2335)).
- When a lab/generated change across several people fails partway, the
  error now lists as applied a shared file whose origin one saved catalog
  already changed, instead of saying it wasn't applied
  ([#2333, partial origin-edit reporting](https://github.com/WGSExtract/wgsextract-cli/issues/2333)).
