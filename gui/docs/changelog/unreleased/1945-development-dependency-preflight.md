## Fixed
- Development startup commands now detect missing or incompatible npm dependencies
  before building and show how to restore the locked dependencies. The check runs
  offline and never installs packages automatically.
