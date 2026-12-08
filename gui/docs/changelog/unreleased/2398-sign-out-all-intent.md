## Fixed

- When Sign out all devices can neither read the remote sessions file nor
  replace it, the devices in that file stay signed out once it can be read
  again. The app keeps the sign-out until the file is replaced, and, when it
  can write a small marker file beside the sessions file, keeps it across a
  restart too. Settings shows the sign-out as waiting to be saved, and
  selecting Sign out all devices again retries it
  ([#2398](https://github.com/WGSExtract/wgsextract-cli/issues/2398)).
