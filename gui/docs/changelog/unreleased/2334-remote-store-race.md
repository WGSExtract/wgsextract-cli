## Security

- A device you signed out can no longer sign back in when the app switches
  workspace or bundle away and back while it retries saving that sign-out
  ([#2334](https://github.com/WGSExtract/wgsextract-cli/issues/2334)).

## Fixed

- When turning on remote access or changing its password fails and the
  previous settings can't be restored, **Settings → Remote access** now says
  the settings file changed only when it did, including when that happens
  just as remote access is being turned off, and otherwise says that
  config.toml still has remote access on
  ([#2334](https://github.com/WGSExtract/wgsextract-cli/issues/2334)).
