## Fixes

- Server job requests stay responsive while a worker starts. A job that
  can't write its log now fails and frees its output folder for the next job.
  Cancelling a finished job returns a conflict, and opening its event stream
  after a restart still reports the final status. On Windows, server workers
  use Job Objects to clean up their child processes.
