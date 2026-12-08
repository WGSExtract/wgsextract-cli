## Changed

- `POST /v1/library/scan` is the local server's one folder scan. It takes
  `depth`: `quick` (the default) stops 8 folders deep, after 10,000 entries
  or after 500 genome files, and says which limit it hit in `limited`. `deep`
  runs in the background with progress at `GET /v1/library/scan/{id}` and
  cancel at `DELETE /v1/library/scan/{id}`. Every scan, including
  `mygenomes scan` and `mygenomes add`, now skips symbolic links,
  reference libraries and DNA-test header templates, and lists online-only
  cloud files without opening or downloading them
  ([#2309, one folder scan](https://github.com/WGSExtract/wgsextract-cli/issues/2309)).

## Removed

- `POST /v1/library/folder-scan` is gone; use `POST /v1/library/scan`
  ([#2309, one folder scan](https://github.com/WGSExtract/wgsextract-cli/issues/2309)).
