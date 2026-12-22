## Fixes

- When `reads realign`, `call deepvariant` or Clair3 calling needs more memory than it has, the message now says whether the limit is the computer's memory, Docker's memory or a cap on the process. For `reads realign` and `call deepvariant` in Docker, it suggests lowering a setting only when that can help, and otherwise says more memory is needed. What runs and what is refused is unchanged ([#2965, memory messages](https://github.com/WGSExtract/wgsextract-cli/issues/2965)).
