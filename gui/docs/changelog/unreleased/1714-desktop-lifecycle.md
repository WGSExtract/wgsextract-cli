## Fixed

- Closing the desktop app, including with Cmd+Q on macOS, stops its background
  server without freezing the window.
- On macOS, **File > Uninstall** sits above the separator and leaves app data
  untouched if the app cannot be moved to the Trash.

## Security

- Desktop updates are cached privately and checked again before installation.
  The desktop window also blocks navigation away from its local app server.
