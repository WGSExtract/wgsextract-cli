## Changed

- The desktop app now runs on a single native Go background service (`wgsextractd`) instead of shipping a separate Node.js server alongside it, cutting installer size and starting faster across macOS, Linux, and Windows.
