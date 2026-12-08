## Fixed

- The genome viewer now reads only the online-only files it named and you
  approved. Approving one file no longer lets reference discovery read, and on
  Windows download, other references' online-only files. When the viewer needs
  another online-only file, such as the chosen reference or its index, it asks
  for that file by name, and continues once you approve it
  ([#2368](https://github.com/WGSExtract/wgsextract-cli/issues/2368)).
