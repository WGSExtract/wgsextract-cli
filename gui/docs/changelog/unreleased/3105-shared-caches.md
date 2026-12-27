## Fixed

- Uninstalling now also removes the Dorado models and annotation data that the
  app's tools saved in the `.cache/wgsextract` folder in your home folder. Data
  that a separate WGS Extract CLI install uses is kept
  ([#3105, caches outlive uninstall](https://github.com/WGSExtract/wgsextract-cli/issues/3105)).
