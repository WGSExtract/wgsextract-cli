## Fixes

- Uninstalling no longer leaves saved tool versions in `~/.cache/wgsextract`.
  They are now kept with the install and removed with it. After an update, the
  first tool check removes files that 0.18.0 or 0.18.1 left there for the same
  install ([#3104, uninstall leftovers](https://github.com/WGSExtract/wgsextract-cli/issues/3104)).
