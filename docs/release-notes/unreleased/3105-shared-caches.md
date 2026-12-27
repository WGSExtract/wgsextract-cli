## Fixes

- Uninstalling now also removes the Dorado models and annotation data that the
  install saved in `~/.cache/wgsextract`, which can be gigabytes. Data that
  another install on the computer uses is kept. Versions up to 0.18.1 did not
  record what they saved, so their files stay; delete that folder yourself if
  no install is left
  ([#3105, caches outlive uninstall](https://github.com/WGSExtract/wgsextract-cli/issues/3105)).
