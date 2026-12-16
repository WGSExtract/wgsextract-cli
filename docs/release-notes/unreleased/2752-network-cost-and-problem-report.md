## Changed

- `report-issue` now includes the short git commit SHA when running from a
  source checkout or VCS dev build (with a direct `.git` fallback when `git` is
  not on `PATH`) and lists every configured folder category cleanly numbered
  (`Folder 1`, `Folder 2`, ...) with redacted paths and per-mount free disk
  space.
