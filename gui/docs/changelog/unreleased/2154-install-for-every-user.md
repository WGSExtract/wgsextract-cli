## Added

- On Windows the installer can install WGS Extract for every user of the
  computer, in `%ProgramFiles%\WGSExtract`: an administrator's account
  installs this way by default, and a standard user still installs for
  themselves. Installing for every user replaces a copy installed for the
  current user, keeping its setup and data, and offers to turn on Windows
  long paths. Updates to a copy installed for every user ask for an
  administrator; a standard user is told to ask one
  ([#2154, install for every user](https://github.com/WGSExtract/wgsextract-cli/pull/2154)).
