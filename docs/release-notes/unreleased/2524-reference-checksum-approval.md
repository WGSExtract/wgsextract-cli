## Fixes

- Desktop and server jobs now ask before verifying cloud-only reference files,
  including annotation tracks and their checksum receipts, detailed GIAB masks,
  staged PharmCAT and VEP files, Clair3 and DeepVariant model weights, and
  retained download checkpoints. If a file
  goes online-only before a job reads it, the job asks you to make that file
  available rather than reporting a generic download error. Approval applies
  to the named files only and does not authorize public downloads.
  Command-line verification is unchanged.
