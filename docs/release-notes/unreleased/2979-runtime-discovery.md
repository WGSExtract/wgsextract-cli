## Fixes

- WGS Extract keeps the first Python or PowerShell runtime on PATH if its
  startup check times out. It tries the next runtime only if the first cannot
  start or returns an error.
