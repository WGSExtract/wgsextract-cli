## Fixes

- Server shutdown stops waiting if job storage hangs. Saved final job records
  survive a restart, and unfinished jobs are marked interrupted.
