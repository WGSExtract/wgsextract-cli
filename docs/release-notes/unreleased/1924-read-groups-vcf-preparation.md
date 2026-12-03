## Fixes

- Alignment rejects sample names and read-group file names containing control
  characters or backslashes, which could otherwise change the SAM header.
- Concurrent commands preparing the same plain VCF can safely share its
  compressed, indexed working copy.
