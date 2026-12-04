## Fixes

- Concurrent jobs under the same account now share SSD working-copy space
  reservations across cache directories on the same volume. A job falls back
  to the original input if its copy and the active reservations would not fit
  ([#2116, shared SSD reservations](https://github.com/WGSExtract/wgsextract-cli/issues/2116)).
