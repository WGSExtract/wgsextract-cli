## Fixed

- Library folder deep scans, genome comparison suggestions, and Python import
  probes now launch through the shared background helper launcher, scrubbing
  internal daemon environment variables (`GFC_*`), prepending the configured
  Python environment's tool directory to `PATH`, isolating each subprocess in
  its own process group, and terminating the entire child process tree cleanly
  on cancellation or timeout
  ([#2761](https://github.com/WGSExtract/wgsextract-cli/issues/2761)).
