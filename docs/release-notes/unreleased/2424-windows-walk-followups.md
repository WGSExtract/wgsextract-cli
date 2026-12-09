## Fixes

- On Windows, staged downloads and other staged writes no longer reject
  cloud placeholder folders just for having a non-link reparse tag. If a
  library on a volume mounted into a folder is refused as a link, configure it
  using the resolved volume path. Versions before Windows 10 version 1709
  warn and use by-path checks instead of the handle walk. If Windows cannot
  verify the opened file's final path (as on some shared drives), the error
  explains that the drive cannot be verified
  ([#2424, Windows handle walk follow-ups](https://github.com/WGSExtract/wgsextract-cli/issues/2424)).
