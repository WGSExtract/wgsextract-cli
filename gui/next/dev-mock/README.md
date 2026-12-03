# V2 mock fixture

Source: `gui/mockups/` at `9db7c9004aa4c99e18f03df778e5bfa5227c5ea3`
on the `mockups/v2` branch. This is the Node server, its `CORE` and seed
dependencies, and generated operation schema data. The standalone CLI still
works; Next uses the exported server factory with its in-memory option.
The CRAM job's last step is indexing, not comparing reads with the source.
The fixture accepts and deduplicates `X-WGSE-Job-ID` like the HTTP server.

To refresh, copy the server and its dependency list (including seed and
schema data) from a new pinned commit, reapply the factory extraction, and
run `npm --prefix gui/next run test:browser`. The bundled fixture contains
only demo data. Do not copy real Library state or add this directory to the
production bundle.

The loopback Next launcher accepts `--mock-guided` for locally testing guided
submissions. It forwards only the guided operation schemas and submissions
and per-job reads to the in-memory fixture, with no request credentials.
It cannot run with `--api real`.
