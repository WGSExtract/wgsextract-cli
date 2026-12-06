## New

- The job log API can serve the saved bytes and resume an interrupted download
  with a single HTTP byte range. The default text preview is unchanged.

## Fixes

- Job log reads reject symlinks outside the log directory and non-regular files.
- On Windows, job logs can be read and downloaded while a job is writing them.
