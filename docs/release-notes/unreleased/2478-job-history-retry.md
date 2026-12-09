## Fixes

- Removing finished jobs from server history now retries a failed record save
  even if the save was still in progress when removal was requested, so a
  temporary write failure need not leave the removal waiting until it times out.
