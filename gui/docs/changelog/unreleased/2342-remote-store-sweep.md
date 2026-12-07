## Security

- Expiring remote sessions are now written back only to the store file they
  were loaded from, so an expiry sweep or response check after switching
  workspace or bundle can no longer copy one workspace's remote sessions into
  another's store file
  ([#2342](https://github.com/WGSExtract/wgsextract-cli/issues/2342)).
