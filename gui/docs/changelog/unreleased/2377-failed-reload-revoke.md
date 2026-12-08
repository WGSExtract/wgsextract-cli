## Fixed

- Signing out one remote device after the remote sessions file failed to load
  no longer signs out every other device. A sessions file that can't be read or
  is damaged is no longer treated as empty: signing out, Sign out all and
  remote sign-in now fail with an error and leave the file unchanged, and the
  next request reads it again
  ([#2377](https://github.com/WGSExtract/wgsextract-cli/issues/2377)).
