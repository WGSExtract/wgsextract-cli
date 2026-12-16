## Fixes

- The Python test suite now configures `faulthandler_timeout = 300` and a
  420-second per-test timeout guard (configurable via `--test-timeout` and
  `@pytest.mark.timeout`), so hung tests dump thread stacks and fail promptly
  instead of running to the CI job limit
  ([#2762, bound hung browser and Python tests](https://github.com/WGSExtract/wgsextract-cli/issues/2762)).
