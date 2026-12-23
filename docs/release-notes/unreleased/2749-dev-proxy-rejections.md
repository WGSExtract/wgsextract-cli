## Fixes

- The development annotation proxy now finishes sending rejection responses before closing connections with unread request data, avoiding intermittent connection-reset errors on Windows.
