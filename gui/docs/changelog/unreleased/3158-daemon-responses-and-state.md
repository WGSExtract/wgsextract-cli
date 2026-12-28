## Fixed
- Manual folder selection works without a running browse service, and viewer track lists keep files whose names differ only by case.
- Photo proxy errors use the requested API format. CLI-only job reruns accept `resume`, `review`, `allow_online_only`, and `online_only_digest` query options.
- Setup reports state-saving errors separately from installation results and discards runtime probes invalidated during setup changes.
- Workspace moves report failures to rewrite configuration or save the new location instead of claiming success.
- Event streams stop writing after cancellation and detect disconnected readers when flushing buffered events.
