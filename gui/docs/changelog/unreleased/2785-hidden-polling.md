## Fixed

- The New UI pauses checks for conversion, verification, folder-scan, download
  and repair progress, result and library metadata refreshes, disk space updates
  and the development-build clock while the window is hidden. Returning to the
  window refreshes these views, including when a previous check is still finishing.
  Pending library metadata and disk space updates share one disk read on return.
- A background library update no longer causes a successful refresh while adding
  files to be reported as failed.
