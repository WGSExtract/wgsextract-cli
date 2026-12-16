## Fixed

- Fixed overlapping Classic UI async updates across storage summaries, setup
  disk-space checks, network-mode refreshes, prerequisite checks, result card
  dialogs, app update checks/downloads/installs, and the browser folder picker
  so slower or cancelled requests no longer overwrite newer results or block
  follow-up actions
  ([#2294](https://github.com/WGSExtract/wgsextract-cli/issues/2294)).
