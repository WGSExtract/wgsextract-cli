## Fixed

- Detached external file and folder opening from the app's process manager so
  opening or revealing results no longer stalls requests or closes the user's
  file manager or browser on shutdown, and fixed Windows Explorer file
  selection for paths with spaces
  ([#2647](https://github.com/WGSExtract/wgsextract-cli/issues/2647)).
- Prevented a port-agnostic `wgse_session` cookie on `127.0.0.1` or `localhost`
  from locking out the local desktop web UI with HTTP 403 while keeping all
  remote-listener session and origin protections intact
  ([#2647](https://github.com/WGSExtract/wgsextract-cli/issues/2647)).
