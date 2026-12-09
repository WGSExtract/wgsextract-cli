## Fixes

- On a local Windows drive, download `.partial` files, mirror staging and the
  server's person-photo thumbnail cache are now opened one folder at a time
  from the drive without following junctions or symbolic links, as on Linux
  and macOS. A folder swapped for a junction after it was checked can no
  longer redirect a write or create a file elsewhere; the download stops and
  names the file instead. On network drives, a file opened through a folder
  swapped for a link that Windows follows is now refused in every run, not
  only in server jobs. A download
  also checks, right before publishing it, that its `.partial` is still the
  file it checked, so a link swapped in and left there is never published
  ([#2416, Windows staged opens follow no junctions](https://github.com/WGSExtract/wgsextract-cli/issues/2416)).
