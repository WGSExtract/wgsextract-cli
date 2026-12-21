## Fixes

- Missing-reference install hints now quote library paths for the current platform, including Windows paths with spaces or a trailing backslash. When the exact catalog code is unknown, the suggested `ref get <CODE>` command keeps the library folder supplied with `--ref` ([#2787, actionable reference errors](https://github.com/WGSExtract/wgsextract-cli/issues/2787)).
