## Fixes

- A download that redirects to a URL WGS Extract refuses to follow, such as a
  non-HTTP address, now fails at once instead of retrying the same refusal for
  about 30 seconds
  ([#2297, test-suite speed](https://github.com/WGSExtract/wgsextract-cli/issues/2297)).
