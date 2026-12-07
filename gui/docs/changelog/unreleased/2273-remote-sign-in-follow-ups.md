## Security

- Signing a device out, **Sign out all devices**, and signing out on the
  device itself now report success only once the sign-out is saved, so
  restarting the app can't sign that device back in after a failed save
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- If turning on remote access or changing its password fails and the previous
  settings can't be restored, remote access is turned off instead of staying
  on with the remote listener stopped. If even that can't be saved, or the
  settings file changed in the meantime, the remote listener stays stopped
  and remote devices can't sign in or use a session on any address the app
  listens on, including the main address of a `--host 0.0.0.0` launch,
  until you change remote access in Settings. Settings says that
  config.toml may still have remote access on with the password you just
  entered
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- The remote listener now updates at launch, after loading a bundle, and after
  moving the workspace in turn with **Settings → Remote access** changes, so
  it can't reopen just after you turn remote access off
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- Signed-in remote devices can no longer pass extra query parameters through
  the person photo route
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).

## Fixed

- The remote sign-in page now uses the browser's language
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- **Settings → Remote access** refreshes the signed-in device list every 10
  seconds, so a device that signs in while Settings is open can be signed out
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- When a device sign-out can't be saved, **Settings → Remote access** keeps
  showing it with **Sign out all devices** to try again, even when no device
  is signed in any more
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- The remote access password fields accept at most 256 characters, and a
  password the app refuses shows the length limit instead of a generic error
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- The privacy guide explains why the desktop address must never sit behind a
  reverse proxy, and how to put HTTPS in front of the remote listener
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
