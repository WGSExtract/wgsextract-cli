## Fixed

- Corrected bundle data-source timeouts, truncated-response handling, section-source tests, and dry-run setup state.
- Fixed row-action status collisions, incomplete BAM-index fallback, and detection of output names beginning with two dots.
- Reject malformed bundle manifests and nonregular workspace files, preserve exact result file sizes, and report bundle-test log failures.
- Keep process termination results tied to their original attempt and avoid reporting exited commands as timed out while draining output.
- Corrected custom mitochondrial-tree download review availability and handling of damaged Windows workspace markers.
- Abort log previews and downloads if the log is truncated during delivery, rather than treating a partial response as complete.
