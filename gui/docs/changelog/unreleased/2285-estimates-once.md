## Changed

- Show run estimates in the New UI only when known and non-zero, consolidated
  into one summary per action strip instead of showing `0 bytes` or `Unknown`
  placeholders or duplicating estimates (#2285).
- Removed the per-action Recheck estimate buttons in guided flows; preflight
  estimates refresh automatically when inputs, dependencies, or window
  visibility change (#2285).
- Omitted unknown ETA placeholders on running jobs and transfers when no time
  remaining is reported (#2285).
