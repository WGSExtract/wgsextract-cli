## Fixes

- Tools configured in one API configuration scope no longer affect tool
  resolution in other scopes. Saving `config.toml` now leaves literal values
  such as Y-DNA tree IDs unchanged instead of treating them as paths.
