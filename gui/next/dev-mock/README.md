# V2 mock fixture

Source: `gui/mockups/` at `9db7c9004aa4c99e18f03df778e5bfa5227c5ea3`
on the `mockups/v2` branch. This is the Node server, its `CORE` and seed
dependencies, and generated operation schema data. The local adaptation is an
exported server factory with in-memory state and optional request and response
hooks for Next's development preview. The fixture accepts client job IDs
and uses its submission schema when checking preflight. The upstream
standalone CLI still works.
The CRAM job's last step is indexing, not comparing reads with the source.

To refresh, copy the server and its dependency list (including seed and
schema data) from a new pinned commit, reapply any missing local adaptations,
and run the contained Next browser tests. The fixture contains
only demo data. Do not copy real Library state or add this directory to the
production bundle.

The loopback Next launcher accepts `--mock-guided` for locally testing guided
submissions. It forwards only the guided operation schemas and submissions
and per-job reads to the in-memory fixture, with no request credentials.
It cannot run with `--api real`.
