## Fixes

- The tool verification script now fails when a required executable cannot run. Public differential-corpus downloads time out on stalled reads and remove incomplete files, and Y-STR convention checks reject manifests with no samples ([#3156, test-suite audit](https://github.com/WGSExtract/wgsextract-cli/issues/3156)).
