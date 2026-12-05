## Fixes

- Jobs say why they stopped. A job stopped by a restart or shutdown, or
  killed by the system, now ends its log with a plain explanation. A job
  stopped by an outside signal, such as the app's service restarting, is
  marked interrupted instead of failed, and a job killed outright mentions
  running out of memory. Messages no longer point to internal server URLs.
