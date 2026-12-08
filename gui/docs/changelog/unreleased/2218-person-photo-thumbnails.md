## Changed

- Sidebar, library table, and person header avatars now request size-bounded
  thumbnails (`64` px and `256` px). When the server can't make thumbnails, the
  app downloads the original photo once and shrinks it in the browser for both
  sizes. A large photo the browser can't shrink, such as HEIC outside Safari, is
  kept in memory only while it's on screen and is revalidated from the browser
  cache when shown again ([#2218, person photo thumbnails](https://github.com/WGSExtract/wgsextract-cli/issues/2218)).
