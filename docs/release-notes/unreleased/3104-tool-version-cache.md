## Fixes

- Uninstalling no longer leaves saved tool versions in `~/.cache/wgsextract`.
  They are now kept with the install and removed with it. Files that 0.18.0 or
  0.18.1 left in `~/.cache/wgsextract/tool-versions` are no longer used and can
  be deleted ([#3104, uninstall leftovers](https://github.com/WGSExtract/wgsextract-cli/issues/3104)).
