## Fixed

- Next Jobs puts reported steps in order when live history catches up after
  the initial snapshot, and ignores repeated events when reconnecting.
- If an uncertain rerun is still absent after refreshing Jobs, the user
  can explicitly unlock retry controls without starting another job.
- Leaving and returning to Jobs no longer lets the same rerun be submitted
  again while its request is in flight or before the accepted attempt is listed.
