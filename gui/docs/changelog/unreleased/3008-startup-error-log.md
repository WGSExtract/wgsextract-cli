## Fixed

- When the desktop app can't start, it now saves the kind of error in
  `startup-error.log` in its log folder, without file paths or access tokens.
  On Windows the log also says when the app was started without an interactive
  desktop, such as from a service or a remote command session.
- The Windows app no longer stays running unseen when it fails to start before its
  window opens, and its local server is stopped before it exits.
