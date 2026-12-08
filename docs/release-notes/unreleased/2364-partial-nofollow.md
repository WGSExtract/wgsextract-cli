## Fixes

- Downloads, their BGZF repair and the gnomAD table build no longer write
  through a `.partial` file, or its `.source` and `.segments` records, that
  is a symbolic link or has another hard link, and a download never publishes
  such a file. A link swapped into the reference library can't make a
  download overwrite or append to a file elsewhere; the download stops and
  names the file instead. On Linux and macOS, download `.partial` files,
  mirror staging and the server's person-photo thumbnail cache are opened one
  folder at a time without following links, so a folder swapped for a link
  after it was checked can't redirect the write. Windows keeps its link and
  file-ID checks and also checks where the opened file really is
  ([#2364, download partials and staging follow no links](https://github.com/WGSExtract/wgsextract-cli/issues/2364)).
