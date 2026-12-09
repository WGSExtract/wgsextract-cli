## Fixes

- In the desktop app and server, ancestry and polygenic scoring retries now
  ask before reading a cloud-only ancestry or calibration reference. Without
  approval, verification stops before opening the file, so an offline retry
  cannot silently download it. CLI reference verification is unchanged.
