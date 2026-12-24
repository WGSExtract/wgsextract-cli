## Fixes

- On Windows ARM64, tools started through a script such as a `.cmd` or
  `.bat` wrapper no longer fail with `missing DOS header`. A tool
  given by name only is now started from the exact `.exe` that was checked
  ([#3004, tools in very deep folders](https://github.com/WGSExtract/wgsextract-cli/issues/3004)).
