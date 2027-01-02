# Classic UI support decision

> **Status:** Retirement dropped from GUI-10 in [#2785](https://github.com/WGSExtract/wgsextract-cli/issues/2785).
> On 2026-12-23, the owner decided not to retire Classic. Classic stays supported.
> This supersedes the draft freeze and removal criteria previously recorded here.

The Svelte New UI (`gui/next/`, served at `/next/`) is the default desktop
interface unless a user saves `ui = "classic"` or passes `--ui classic`
(`daemon/internal/server/routes_assets.go`). Classic
(`gui/app/web/src/client/`, served at `/classic/`) remains supported; the
New UI being the default does not imply a Classic feature freeze or retirement.

## Capability comparison

The following comparison is retained from the retirement draft as background,
not as current parity certification or gates for retiring Classic. The generic
third-party bundle scope question is separate from the decision to keep Classic.

| Capability | Classic (`/classic/`) | New UI (`/next/`) | Gap / Notes |
| --- | --- | --- | --- |
| Library, people, file assignment, primary selection, repair flows | Bundle page tables & forms | Native Library, Person pages, File Detail, Fix Review | Parity reached; New UI is primary |
| Analysis tools & CLI operations | JSON bundle pages (`examples/WGSExtract/pages/*.json`) | Task Registry & curated recipes (`gui/next/src/tasks/`, verified by `tasks.test.ts` that every API op is reachable) | Parity reached; verified by automated coverage test |
| Guided flows (DNA tests, Convert, Ancestry, YFull/cFASTA, HIrisPlex-S) | Multi-step bundle pages | Dedicated guided views in `gui/next/src/guided/` | Parity reached |
| Jobs, live progress, logs, reruns, alternate output, history removal | Classic job status strip & terminal stream | Shared global SSE Jobs store, incremental log tail, failure advice, step timeline | Parity reached |
| Reference genomes & reference data | Bundle prerequisite pages & install tables | Native Reference genomes & Reference data pages with consent dialogs | Parity reached |
| Installed programs & setup | Classic setup & prerequisites modal | Native Installed programs & onboarding setup flow | Parity reached |
| Built-in Genome Viewer (`igv.js`) & offline Gene Page | Hosted inside Classic client (`app/web/src/client/viewer*`, `gene-page*`) | Embedded/routed via `ViewerView.svelte` and Gene task route | Shared Classic-hosted assets |
| Settings, workspace moves, remote access, privacy/consent, Report issue | Classic settings page | Native Settings, Remote Access, Report issue pages | Parity reached |
| Arbitrary third-party JSON bundle conformance (`tests/conformance/*`) | Generic JSON bundle renderer | WGS Extract–specific views | **Classic-only:** generic bundle runner (decide whether third-party bundles remain in scope for v1.0) |
| Custom JS data-source transform modules in external bundles | Supported by Classic page renderer | Not used by New UI | **Classic-only:** tied to generic bundle renderer decision |
