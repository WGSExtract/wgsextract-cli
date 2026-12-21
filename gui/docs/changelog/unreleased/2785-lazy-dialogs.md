## Changed

- Opening the New UI's Library no longer loads code for the About dialog or
  Library editor. Their code loads when needed and is reused on later openings
  without adding loading panels to the page. If a dialog fails to load, opening
  it again retries; the Library also shows a message when its editor cannot open
  ([#2785, desktop performance audit](https://github.com/WGSExtract/wgsextract-cli/issues/2785)).
