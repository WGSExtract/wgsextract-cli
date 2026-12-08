## Changed

- `POST /v1/library/scan` is the local server's one folder scan. It takes
  `depth`: `quick` (the default) stops 8 folders deep, after 10,000 entries
  or after 500 genome files, and says which limit it hit in `limited`. `deep`
  runs in the background with progress at `GET /v1/library/scan/{id}` and
  cancel at `DELETE /v1/library/scan/{id}`. The server keeps a finished deep
  scan's plan, and `POST /v1/library/import` imports it by `scan_id` with
  only the user's `decisions` (file IDs per person, at most 50,000 per
  import), so a large plan never has to be sent back
  ([#2309, one folder scan](https://github.com/WGSExtract/wgsextract-cli/issues/2309)).
- `mygenomes scan`, `mygenomes add` and a `deep` scan now stop 64 folders
  deep or after 2,000,000 entries, and say so. Every scan skips symbolic
  links inside the folders it scans and reports how many (`skipped_links`;
  "Skipped N symbolic links" on the command line), so files kept elsewhere
  through links need their own scan. A file or folder you name through a
  link is still scanned. Scans also skip reference libraries and DNA-test
  header templates. On Windows they list online-only cloud files without
  opening or downloading them
  ([#2309, one folder scan](https://github.com/WGSExtract/wgsextract-cli/issues/2309)).
  macOS online-only files are not detected yet
  ([#2443, online-only files on macOS](https://github.com/WGSExtract/wgsextract-cli/issues/2443)).

## Removed

- `POST /v1/library/folder-scan` is gone; use `POST /v1/library/scan`
  ([#2309, one folder scan](https://github.com/WGSExtract/wgsextract-cli/issues/2309)).
