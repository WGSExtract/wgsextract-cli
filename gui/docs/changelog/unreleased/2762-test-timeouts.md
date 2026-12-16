## Fixed

- New UI Node test and browser test runs now enforce a 120-second per-test
  timeout (`--test-timeout=120000`) locally and in GUI CI so a hung browser test
  stops promptly
  ([#2762](https://github.com/WGSExtract/wgsextract-cli/issues/2762)).
