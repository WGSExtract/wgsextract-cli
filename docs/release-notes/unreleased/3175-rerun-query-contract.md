## Fixes

- The server documentation and OpenAPI description now list the daemon's supported rerun query options and JSON download-approval exchange. Unsupported download query examples have been removed. Reruns also reject an explicitly empty online-only approval digest, as they already reject other malformed digests. Offline defaults and download consent are unchanged ([#3175, rerun query options](https://github.com/WGSExtract/wgsextract-cli/issues/3175)).
