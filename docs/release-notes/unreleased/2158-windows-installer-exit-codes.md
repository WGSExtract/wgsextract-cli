## Fixes

- On Windows, `install_windows.bat` and `uninstall_windows.bat` now exit with
  code 1 when a step fails. Run from PowerShell or a script, some failures
  ended with exit code 0, as if they had succeeded
  ([#2158](https://github.com/WGSExtract/wgsextract-cli/pull/2158)).
