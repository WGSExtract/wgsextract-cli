## Added

- **Settings → Remote access** shows HTTPS addresses when you set
  `server.remote_tls_cert` and `server.remote_tls_key` in `config.toml`.
  Remote access stays off until you turn it on. Existing HTTP sessions do
  not carry over to HTTPS. Sign in again after switching to HTTPS.
  If you already use an HTTPS proxy, sign in once more after updating.
