## Fixed

- Readable job and tool receipt links now resolve short job IDs against the
  union of listed and cached jobs so an 8-character prefix collision fails as
  ambiguous instead of opening a different job.
