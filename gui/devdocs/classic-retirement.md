# Classic UI Retirement Criteria

> **Status:** Draft parity checklist and proposed freeze criteria (GUI-10).
> Activating a Classic feature freeze or removing `/classic/` requires explicit
> owner sign-off.

The Svelte New UI (`gui/next/`, served at `/next/`) is now the default desktop
interface unless a user saves `ui = "classic"` or passes `--ui classic`
(`daemon/internal/server/routes_assets.go`). Maintaining both UIs in parallel
doubles test, localization, and review churn. This document records what
Classic (`gui/app/web/src/client/`) still provides relative to the New UI and
the objective criteria for freezing and eventually retiring Classic.

## Parity checklist

| Capability | Classic (`/classic/`) | New UI (`/next/`) | Gap / Notes |
| --- | --- | --- | --- |
| Library, people, file assignment, primary selection, repair flows | Bundle page tables & forms | Native Library, Person pages, File Detail, Fix Review | Parity reached; New UI is primary |
| Analysis tools & CLI operations | JSON bundle pages (`examples/WGSExtract/pages/*.json`) | Task Registry & curated recipes (`gui/next/src/tasks/`, verified by `tasks.test.ts` that every API op is reachable) | Parity reached; verified by automated coverage test |
| Guided flows (DNA tests, Convert, Ancestry, YFull/dFASTA, HIrisPlex-S) | Multi-step bundle pages | Dedicated guided views in `gui/next/src/guided/` | Parity reached |
| Jobs, live progress, logs, reruns, alternate output, history removal | Classic job status strip & terminal stream | Shared global SSE Jobs store, incremental log tail, failure advice, step timeline | Parity reached |
| Reference genomes & reference data | Bundle prerequisite pages & install tables | Native Reference genomes & Reference data pages with consent dialogs | Parity reached |
| Installed programs & setup | Classic setup & prerequisites modal | Native Installed programs & onboarding setup flow | Parity reached |
| Built-in Genome Viewer (`igv.js`) & offline Gene Page | Hosted inside Classic client (`app/web/src/client/viewer*`, `gene-page*`) | Embedded/routed via `ViewerView.svelte` and Gene task route | Verify standalone packaging if Classic shell is removed |
| Settings, workspace moves, remote access, privacy/consent, Report issue | Classic settings page | Native Settings, Remote Access, Report issue pages | Parity reached |
| Arbitrary third-party JSON bundle conformance (`tests/conformance/*`) | Generic JSON bundle renderer | WGS Extract–specific views | **Classic-only:** generic bundle runner (decide whether third-party bundles remain in scope for v1.0) |
| Custom JS data-source transform modules in external bundles | Supported by Classic page renderer | Not used by New UI | **Classic-only:** tied to generic bundle renderer decision |

## Proposed phase gates

### Gate 1 — Freeze Classic (owner approval required)

1. Confirm whether third-party generic JSON bundles remain a v1.0 deliverable
   or move out of scope for the desktop app.
2. Confirm no open release-blocker regressions exist in the New UI across
   Windows, macOS, and Linux (including Genome Viewer and Gene Page).
3. Once approved, freeze `gui/app/web/src/client/` to security, crash, and
   data-loss fixes only; stop adding new feature parity work or routine
   refactors to Classic.

### Gate 2 — Remove Classic UI (future major/minor release, owner approval required)

1. One full shipped release cycle with the New UI as default and Classic frozen
   without user-reported workflow blockers requiring Classic fallback.
2. Extract any still-shared viewer/picker modules (`browser-path-picker.ts`,
   IGV/Gene Page assets) out of `gui/app/web/src/client/` into shared modules.
3. Announce removal in release notes and migrate saved `ui = "classic"`
   settings cleanly to `next`.
