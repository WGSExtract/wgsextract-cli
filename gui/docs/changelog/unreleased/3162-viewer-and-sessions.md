## Fixed

- The viewer rejects damaged BFA footer counts before large allocations and does not advertise rsID tables that its lookup reader cannot search. Viewer file opening releases the parent directory handle when restoring the I/O policy fails.
- Remote session lists and eviction compare timestamps chronologically, including fractional seconds. Delayed activity updates no longer replace newer timestamps, and sessions removed by another instance no longer leave stale timestamp-cache entries.
