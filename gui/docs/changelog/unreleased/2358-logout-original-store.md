## Security

- Signing out a remote device after switching workspace or bundle now revokes
  its session in the store file it signed in against, so switching back no
  longer makes the signed-out session work again. A sign-out whose write fails
  stays pending for that file until a retry saves it, and Sign out all,
  changing the password or turning remote access off now also revoke sessions
  in other store files this app session has opened
  ([#2358](https://github.com/WGSExtract/wgsextract-cli/issues/2358)).
