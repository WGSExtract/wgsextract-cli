## Added

- Until setup has succeeded, the Setup section has Report a Problem. It opens
  a pre-filled GitHub issue with the app and system versions and the failed
  setup step's output, with your home folder and user name removed; the full
  bug report needs the CLI that setup installs
  ([#2150](https://github.com/WGSExtract/wgsextract-cli/pull/2150)).

## Fixed

- The update offered before first-time setup has finished has Not Now next to
  Download, so setup can carry on in the installed version
  ([#2150](https://github.com/WGSExtract/wgsextract-cli/pull/2150)).
- On Windows, setting up the WGS Extract CLI after an app update no longer
  fails at once with "Cannot lock WGS Extract CLI setup". Setup waits for
  another Setup to finish, stops one left running by an app that has closed,
  and otherwise says what to do. Installing an update stops a running Setup
  first ([#2150](https://github.com/WGSExtract/wgsextract-cli/pull/2150)).
