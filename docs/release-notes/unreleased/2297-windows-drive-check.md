## Fixes

- On Windows, commands that check whether a drive is fast or slow before making
  a working copy no longer wait two to three seconds for PowerShell each time.
  On a busy computer that check could time out, so the drive type stayed unknown
  ([#2297, faster test suite](https://github.com/WGSExtract/wgsextract-cli/issues/2297)).
