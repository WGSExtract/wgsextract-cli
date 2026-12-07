## Fixes

- `mygenomes remove` no longer deletes an entry folder that holds another
  entry, a file removed from the entry, or an unlisted lab file; it refuses
  and says what to move out first. A `genome-config.toml` with a `[[files]]`
  record missing its path or role now counts as unreadable for removal and
  output deletion, so the file it describes isn't mistaken for an output
  ([#2304, `mygenomes remove` deleting nested and excluded files](https://github.com/WGSExtract/wgsextract-cli/issues/2304)).
