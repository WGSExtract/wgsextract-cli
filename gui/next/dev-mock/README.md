# V2 mock fixture

Source: `gui/mockups/` at `9db7c9004aa4c99e18f03df778e5bfa5227c5ea3`
on the `mockups/v2` branch. This is the Node server, its `CORE` and seed
dependencies, and generated operation schema data. The local factory adds
in-memory sessions and an optional request hook for guided fixture results;
the upstream standalone CLI still works.

To refresh, copy the server and its dependency list (including seed and
schema data) from a new pinned commit, reapply the factory extraction, and
run `npm --prefix gui/next run test:browser`. The bundled fixture contains
only demo data. Do not copy real Library state or add this directory to the
production bundle.
