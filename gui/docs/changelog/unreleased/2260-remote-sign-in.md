## Added

- Added optional remote sign-in under **Settings → Remote access** (**Allow signing in from other devices**, off by default). Turning it on stores a salted scrypt password hash in `config.toml`, starts a separate all-interfaces remote listener (configurable via `server.remote_port`, keeping the desktop listener loopback-only), displays the connection URL(s) with an unencrypted-HTTP/Tailscale notice, serves a password sign-in page without the desktop API token to non-desktop devices, sets a 30-day `HttpOnly`, `SameSite=Strict` (and `Secure` over HTTPS) session cookie with rate-limited failures, and lists signed-in devices with per-device sign-out. Changing the password ends every session while keeping remote access on and listening; turning remote access off ends every session and stops the remote listener.

## Security

- Restricted pages and endpoints that embed or serve the desktop API token to trusted local desktop requests, and limited signed-in remote sessions to browsing the Library and viewing or downloading results within allowed folders while refusing job submission, settings changes, and removals.
