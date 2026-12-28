## Fixed

- New job results are marked out of date when an inherited configuration file
  changes or a configuration layer is added or removed. Unchanged file contents
  keep results current, including after touching or restoring configuration files
  or restarting the app. Online-only configuration files are checked by size and
  modification time without downloading their contents. Downloading or evicting an
  unchanged configuration file does not mark a result out of date. Older job records
  retain their existing main-config timestamp and input/output checks; they are
  not marked out of date just because the app was upgraded
  ([#3169](https://github.com/WGSExtract/wgsextract-cli/issues/3169)).
