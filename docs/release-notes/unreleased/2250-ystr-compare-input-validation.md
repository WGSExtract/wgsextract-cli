## Fixes

- `lineage y-str --compare` now rejects non-UTF-8 exports and Excel-mangled or
  non-numeric multi-copy cells (such as `14-Nov` or `11-Apr`) with clear
  user-facing errors instead of crashing with a traceback or reporting a
  misleading allele offset, and normalizes decimal commas in
  semicolon-delimited exports
  ([#2250, y-str --compare input robustness](https://github.com/WGSExtract/wgsextract-cli/issues/2250)).
