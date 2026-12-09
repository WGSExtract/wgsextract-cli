## Fixes

- An ancestry retry now asks before reading a cloud-only reference. Without
  approval, reference verification stops before opening the file, so an
  offline retry cannot silently download it.
