# WGS Extract’s next desktop UI

Phase zero establishes a separate web app, not another renderer for the classic
JSON page bundle. The [v2 mockups](https://github.com/WGSExtract/wgsextract-cli/tree/mockups/v2/gui/mockups)
set the visual and interaction direction: Library is Home, files belong to
people, work appears next to the file it affects, and status is communicated in
words as well as color. The New UI is the default unless the saved setting
(`ui = "classic"`) or a `--ui classic` override selects Classic
(`daemon/internal/server/routes_assets.go`). The installed app uses the local
Go daemon (`wgsextractd`); individual screens still depend on the routes
available in the installed CLI.

## Framework decision

|                         | Svelte 5                                                                                                                                                                          | React                                                                                                                                                          | Solid                                                                                                                                        |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| Browser cost            | Compiles templates to DOM updates and ships a small runtime. This scaffold’s production build is ~27 KB JS and ~4 KB CSS gzipped, including the shell and icons.                  | React plus React DOM start at a higher runtime cost; splitting routes can defer app code, not the renderer.                                                    | Compiled JSX plus a small signals runtime; likely the smallest baseline of the three.                                                        |
| Job stream              | `$state` and `$derived` let a keyed row subscribe to one job’s fields. No need to rerender the Library on every event.                                                            | A keyed external store with `useSyncExternalStore` or selectors works well. Putting progress in broad context or parent component state would fan out updates. | Signals and keyed stores give the same targeted update model; JSX does not imply a virtual DOM here.                                         |
| Forms, a11y, i18n       | Native controls, compiler accessibility warnings, and Svelte libraries such as Bits UI and Paraglide. JSON Schema validation is framework-agnostic.                               | Broadest ecosystem and examples: React Hook Form/RJSF, React Aria, react-i18next. JSX requires an additional a11y lint rule.                                   | Native controls and Kobalte cover common patterns; fewer ready-made schema form and i18n integrations.                                       |
| Testing and familiarity | Svelte Check, browser contracts via Playwright, and plain TypeScript unit tests. Component syntax is close to the repo’s HTML/TypeScript and the mockups; runes are new to learn. | Most familiar to contributors and coding agents and has the deepest Testing Library ecosystem. This repo would still be adopting React from scratch.           | Straightforward Playwright and Solid Testing Library; fewer team examples and more room for agents to mistake its JSX lifecycle for React’s. |

Use **Svelte 5 + Vite**. Solid is a credible alternative if runtime cost becomes
the binding constraint; React is stronger if extensive third-party accessible
forms become the priority. The size figure is for this implementation, not a
same-app benchmark. Measure real Jobs and generated forms before introducing
another runtime or state library.

## Runtime and data

- **Phase 0:** Vite calls the pinned v2 mock server on the same origin. The
  preview reads Library and disk inventory and subscribes to file-producing
  jobs’ SSE. Unknown progress stays indeterminate. The classic backend serves
  the built app under `/next/`, with an explicit Classic escape route at
  `/classic/`. Next Jobs uses the installed CLI job server through the
  same-origin `/api/next/jobs` bridge. It does not use the mock proxy in a
  packaged build. Neither the Next components nor their data adapter consume page
  definitions, arbitrary scripts, or classic result-card HTML.
- **Phase 1:** the desktop host owns a CLI server session through the local
  Go daemon ([`daemon/`](../../daemon/)) using the same installed runtime,
  selected workspace/config and process lifecycle for both Classic and the
  New UI so the two frontends never compete for server state. The Go daemon
  ([`daemon/internal/jobs/`](../../daemon/internal/jobs/) and
  [`daemon/internal/server/`](../../daemon/internal/server/)) runs native
  jobs and bridges to `wgsextract` on loopback without attaching to an
  external server's discovery file. A conflict on the state directory surfaces
  as an unavailable server.
- **Credential handoff:** the host keeps the CLI bearer in memory and attaches
  it to requests through an allowlisted same-origin bridge. The webview gets
  the address of that bridge and the existing per-launch shell credential,
  with exact-origin checks. The CLI bearer never appears in frontend storage,
  page URLs, command lines or logs. Viewer bytes use a separate restricted
  session, not the CLI bearer. Production CSP needn’t grant the app arbitrary
  origins or relax loopback CORS. All API access follows
  [the server contract](../../docs/server.md); server path guards remain
  authoritative and the host does not enable destructive operations by default.
  Next uses [`desktopRequest`](src/desktop-api.ts) and
  [`watchServerEvents`](src/server-events.ts) to carry the shell credential
  in a header in desktop builds. Requests that handle special HTTP statuses
  use `desktopFetch` and pass failures to `checkDesktopResponse` for the
  same structured errors and sign-in handling. The Vite preview has no
  desktop credential.
- **Transport:** separate catalog/schema queries, library snapshots, job
  state, and lazy result/manifest queries. Key state by operation, person/file
  or job ID. Use `GET /v1/ops[/{op}]` to discover a command,
  `POST /v1/ops/{op}` to submit it, and read `/v1/jobs/{id}` plus `/events`
  for progress. Use server event IDs when supported, abort unused streams and
  reconcile from a job snapshot after reconnect/restart; pool or bound streams
  so they leave capacity for Cancel and other requests. Only use numeric
  progress supplied by the server, never elapsed-time guesses. Terminal state
  refreshes affected snapshots and manifests; rerun returns a new ID and may
  resume earlier steps if the operation supports it.
- **Errors and results:** separate connection/reconnect failures, HTTP error
  `code` (`usage`, `path_not_allowed`, `destructive`, unauthorized, missing,
  conflict), and a job ending `failed`/`cancelled`/`interrupted`. Never retry
  a non-idempotent submit blindly; reconcile the job list first. Read
  manifest outputs, warnings and errors from the job or
  `GET /v1/manifest?path=…`; fetch `full=1` only for requested provenance.
  Group errors by stable codes and keep raw messages in diagnostics, not
  in code that decides what to fix.

The Jobs bridge can list jobs, read a saved result or log, stream progress,
stop an active job and rerun a finished one. It never replays old network
consent. Analysis reruns stay offline. Downloads are shown separately, with
bytes, ETA when available and Stop. For supported catalog HTTP transfers the
host reads a plan from the CLI, discloses recipients and the local destination,
and issues a single-use approval for that plan, job and current Network mode.
It checks the policy again on confirmation; Off never sends a request. The CLI
revalidates the plan and keeps the worker within its public download scope.
Other network work must be authorized from its original tool.
The States sheet under Jobs uses the same server snapshot to show loading,
empty, disconnected and saved states. It shows the latest real record per
status and links to the existing result view. A refusal before submission
doesn't create a job, and library, viewer and phone state aren't mocked there.
Opening Jobs or a result can start the local CLI server. Background polling
only uses an already-running session. The renderer falls back to snapshots
when the CLI cannot serve a long-lived stream without blocking controls.

## Forms, routes and locale

Use JSON Schema for types, descriptions, constraints and defaults; validate
locally for feedback and submit to the CLI for authoritative validation. Render
enums, booleans, numbers, arrays and declared file fields with labelled native
controls before adding specialist widgets. Don’t infer file semantics from a
field’s spelling, or submit omitted fields as empty strings (which can change
CLI defaults). Propose field `x-ui-group` and boolean `x-ui-advanced` plus an
ordered `x-ui-groups` list with stable translation keys. Without annotations,
show required fields first and keep all supported fields reachable. Ignore
unknown vendor metadata and test for schema drift against the supported CLI.
Grouping is presentational: no change to CLI validation or scientific defaults.

Use History API path routes under `/next/` (such as `/next/people/<slug>`,
`/next/tasks`, `/next/task/<task>/<person>/<file>`, `/next/jobs/<short-id>`,
`/next/gene`, `/next/programs` and `/next/references/genomes`), with the Node
app server, Tauri shell, phone access and dev server serving `index.html` for
any `/next/*` path. People and files use readable `<name>-<suffix>` slugs
derived deterministically from their stable IDs (looked up by suffix so renames
keep links working), or just the short suffix when **Settings → Display → Use
names in links** is turned off. Query strings stay for real parameters
(`?tool=…`, `?op=…`, `?genome=…`), not identity. The task registry in
`src/tasks/registry.ts` lists every task, its goal group, the file kinds it
reads and the tool forms it wraps; the Tasks page, task pages, the person
page's short list and search all read it. Guided pages share the task header
in `TaskPage.svelte` and the source card in `guided/SourceField.svelte`.
**All options** adds schema-backed fields to the guided run, without mounting
another source picker or submitter. The option drafts stay active when the
section closes. Explicit tool or operation links still open the full form.
Learn's bundled lessons and glossary use `/next/learn/<lesson>/<section>` and
`/next/learn/glossary/<term>` for deep links. They fetch no public content;
an explicit documentation click goes through the desktop's
consent-gated `/api/docs/open` with an exact public URL allowlist.
The project website renders the same lesson and glossary components with
Svelte SSR (`scripts/build-learn-site.mjs` loads `routes/learn/site-render.ts`).
That entry sets the website-mode context from `site-mode.ts`, so glossary terms
become plain links with the definition as a title, `site-links.ts` points app
links at website pages or names app-only tasks as desktop app text, and the
build substitutes `SiteExternalLink.svelte` for `ExternalLink.svelte`, so
documentation links become ordinary links. The app never sets that context.
With `--client-dir`, the same script also builds one classic script per
interactive island in `site-islands.ts` (Coverage breadth, Read support, the
glossary search); `site-client.ts` hydrates the server-rendered island with its
inlined strings, so the static HTML stays the no-JavaScript fallback.
Long-running job state belongs to the data layer, not a particular route.

The Next genome viewer entry opens the desktop host's existing `/viewer`
document in the same window. IGV, track checks and scoped file grants are
shared with Classic; Next does not put sample paths or credentials in its
viewer link. The local Next theme and a fixed Back link identify the
handoff. Phone access only explains the planned pairing safeguards until
the desktop has a separate gateway and scoped per-device authorization.

Next uses the desktop host’s saved interface language, or the system language
when there is no saved choice. `strings.ts` and the feature text modules read
from `next.*` entries in `gui/resources/BuiltinStrings`, compiled into the UI
with shared desktop labels. Use literal keys so `just gui-lint` can find
missing or unused entries and mismatched placeholders. Missing translations
fall back to English at runtime. Format counts, dates and numbers with `Intl`
using the active language. Names, paths and raw CLI diagnostics are data,
never translation keys.
ESLint rejects hard-coded copy in markup, user-visible attributes and script
expressions (`scripts/eslint-localization.mjs`). Add brand names to its list. If
nobody sees the text, disable the rule on that line and give the reason.

Use labelled controls, semantic landmarks and tables, visible keyboard focus,
text with status indicators, a skip link, and native determinate/indeterminate
progress. On route changes, move focus to content; announce status transitions
rather than every progress tick. Match the user’s theme and reduced motion,
check both color schemes for contrast, and test keyboard navigation and narrow
widths. Keep the system font and icons local.

## Consent and packaging

Tasks batch analyses use the CLI's existing single-input recipes. Open
**Run for several people…** on `/next/tasks` to choose an analysis and people. There is no batch picker on the Library home page. Legacy Library
`#batch-analysis` and `#library-batch-operation` links redirect to Tasks with
the picker open. The batch picker ranks compatible Library files once per
person and the review combines
offline preflight estimates. An estimate is not a scheduling forecast.
Persisted receipts count as current only with matching recipe parameters and
local input/output identity; the desktop ignores receipts older than the
workspace configuration. The Tasks batch summary lives in the app session;
individual jobs are visible in Jobs after reload. The local queue admits
lineage and kit batches together and cancels still-queued peers if an analysis
reports missing public data, even when the Library isn't open. Per-job output
folders keep fixed filenames (such as `haplogrep_results.txt`) from overwriting
another person's result.

The batch can approve only catalog FASTAs and the pinned ancestry panel,
through the desktop's public-reference review. The analysis job always runs
offline. Other prerequisites, including Haplogrep and Yleaf trees and
microarray liftOver chains, must already be installed; the batch doesn't
enable an analysis's network option to obtain them. The current Y restriction
uses the Library's recorded sex facts, with unknown left eligible and warned.

Use the existing host settings and consent policy shared with setup and
updates. The installed Phase 0 app makes no automatic network requests.
The native update menu reuses the shell’s consent-checked updater; Classic
and Next use the same consent store. Next opens a standalone welcome screen
when network consent is pending. Choosing to stay offline opens the Library
and Add actions without starting a download or installing any tools.
Tool inventory checks run the CLI server's `tools/list` operation in Off mode.
Only the on-device inventory requests diagnostic locations and environment
metadata. Setup and the copyable problem report use the redacted summary.
Settings show home-relative workspace labels and local free space; the workspace
picker and save APIs still use actual paths.

Reference data compares the exact identity returned by the library with the
local reference inventory. Files with only a detected build get no inferred
catalog match or file-specific download action. The catalog offers a consent
review for supported transfers, and Checks and indexes keeps local maintenance
separate from public downloads.
Next edits a narrow allowlist in the same TOML settings file as Classic.
In Phase 1
the bridge must enforce effective Off/Low/Full settings at dispatch, alongside
the server’s operation-specific opt-ins. Downloads name source and destination
before approval. Sample-derived data needs a separate opt-in naming what will
be sent and to whom. A host binding for phone access is a separate permission,
not part of launch or setup.

The existing Tauri installer includes `gui/app/dist`; `npm run build:next`
builds into `gui/app/dist/next` for the same window and package. No second
installer or runtime. Both sidebars can switch interfaces in the current
window and save `ui` in the desktop `settings.json`. The **Interface** setting
in either UI only changes the next launch. `--ui next` or `--ui classic`
overrides the starting page, not explicit sidebar switches; for Tauri
development use `npm --prefix gui/app run tauri:dev -- -- -- --ui next`
(npm’s separator followed by Tauri’s runner and application separators).

The mock server is a pinned development fixture copied from mockups/v2
(`9db7c9004aa4c99e18f03df778e5bfa5227c5ea3`), not a Git dependency or a runtime
service. This makes CI and the preview reproducible from one checkout while
the review branch changes. [`dev-mock/README.md`](dev-mock/README.md) records
the subset and update rules. Only the Vite launcher imports the fixture; it
binds the mock to loopback with isolated in-memory state and forwards only
the needed read/SSE routes. The mock clock, state-changing endpoints and
fixture files are not included in the packaged app.

```sh
npm --prefix gui/next ci --ignore-scripts
npm --prefix gui/next run dev -- --host 0.0.0.0 --port 5173
```

Open `http://<LAN-or-Tailscale-IP>:5173/next/` only on a trusted network. A
custom DNS name needs an explicit `--allowed-host NAME`. Use loopback (the
default) unless reviewing from another device. `just gui-dev --ui next`
starts the same synthetic demo; `just gui-web --ui next` opens a browser too.
`npm --prefix gui/app run dev -- --ui next` exposes the same launcher switch.
The mock intentionally does not write desktop preferences; a regular classic
web run uses the persisted desktop-development setting and built assets.

For the guided ancestry workflow, `--mock-guided` allows same-origin
submissions for `ancestry/admixture` and the two lineage operations on the
loopback mock. The preview does not fetch models or read real genomes.
The guided form uses a new output directory per run under `WGSEv6` beside
the source, so operations with fixed report names cannot overwrite one
another. Use the full tool form to choose a different output location.

For guided DNA exports, pass `--mock-guided` to the Next dev launcher. It
adds same-origin microarray submissions to the loopback mock only. The form
checks the operation schema before enabling submission and sends
`download: false`. Running against real genomes requires the authenticated
desktop bridge; the mock does not read or write genome files.

### Development against the real CLI

Start a version of `wgsextract serve` with `/v1/library` and `/v1/disks`.
Bind it to `127.0.0.1` and give it only the folders you intend to list.
Use its private discovery file (outside `gui/next`):

```sh
npm --prefix gui/next run dev -- --api real \
  --server-json /path/to/state/server/server.json
```

By default, only Library, disk inventory and job list, status, log and event GETs
are proxied. The CLI bearer stays in the Node process; the browser never receives it. Restart Vite after
the CLI server restarts. The packaged preview is unchanged.

To test library edits on your own computer, start the CLI with `--allow DIR` for
the folders you want to browse, and add `--library-edits` to the loopback
Vite command above. Keep the CLI state directory outside those folders.
The opt-in proxies guarded browsing, same-origin registration, person editing
and removal, and the visibility/restore controls. Removing someone unassigns
their files; unlisting a file hides it until restored. Neither affects the
genome files or results. LAN review doesn't proxy these edits or the hidden
inventory. The opt-in local comparison can suggest a person, but you still
have to choose one and confirm Add file.
The CLI stores the association in its local server state and leaves the
original file in place. The opt-in is refused on non-loopback hosts.

Non-loopback real mode also requires `--review-password-file PATH`. Create
it outside the Vite root with `umask 077; openssl rand -hex 32 > PATH` and
give the reviewer the password privately (username: `review`). Vite's host
checks remain enabled. HTTP Basic authentication does **not** encrypt the
password or personal library metadata: use loopback or an encrypted private
network such as Tailscale, never a public or untrusted network. Stop the
review listener when done. The mock remains the default for LAN demos.

## Test plan

`just gui-lint` runs ESLint and Svelte Check (strict TypeScript);
`just gui-test` runs Next’s unit tests and the classic GUI suite, including
switch persistence/precedence and API auth. `gui-ci.yml` already includes the
`gui/next/**` subtree through its `gui/**` filter and runs the Chromium preview
test against the real v2 mock HTTP server. The browser test covers loading
recovery, routing, rendering, progress updates, themes, and refusal to proxy
mock writes. It captures 1440 × 900 screenshots in `out/next-home/`.

For Phase 1 add small real-server contract tests with local fixtures: schema
validation, at least one operation, progress and terminal manifest, offline
launch and guarded path failure. Keep mocked browser tests for uncommon job
transitions; large genome runs qualify actual analysis workflows rather than
the Phase 0 scaffold.

### Guided conversion

Convert submits existing typed operations (`reads/convert`, `reads/sort`,
`reads/subset`) with networking
off. Each run writes into a separate `convert-*` directory under the selected
folder or the source's `WGSEv6` output area. Person-scoped forms use only ready
BAM/CRAM files assigned to that person. The task leaves the source in place
and does not claim read-for-read verification. Links use `/next/jobs/<id>`; when
the Jobs view is present, let it handle this route before the preview fallback.
The same-origin bridge must forward the conversion's `X-WGSE-Job-ID` header
unchanged so a lost reply can be recovered without starting a second job.
To review synthetic submissions use `--mock-guided` on loopback only; do not
enable it on the real API review server.

## CLI gaps for v0.14.0

These are capabilities, not commitments to the mock’s exact payloads. The
[mock API spec](https://github.com/WGSExtract/wgsextract-cli/blob/mockups/v2/gui/mockups/MOCK_API.md)
also defines review-only controls (clock, scenarios, generated demo files);
none belong in the real server.

| Gap                                                                                                                                                       | CLI issue                                                                                        |
| --------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| Library index, guarded registration, people CRUD, file assignment and unlisting (`/v1/library` family)                                                    | [#1994 · People and genome library](https://github.com/WGSExtract/wgsextract-cli/issues/1994)    |
| Local same-person suggestion when adding a file                                                                                                           | [#1995 · Same-person suggestion](https://github.com/WGSExtract/wgsextract-cli/issues/1995)       |
| Compute capabilities (`GET /v1/system`)                                                                                                                   | [#1996 · System capabilities](https://github.com/WGSExtract/wgsextract-cli/issues/1996)          |
| Disk free space and reservations (`GET /v1/disks`)                                                                                                        | [#1997 · Disk inventory](https://github.com/WGSExtract/wgsextract-cli/issues/1997)               |
| Typed preflight (`POST /v1/estimate` or structured dry-run)                                                                                               | [#1998 · Structured preflight](https://github.com/WGSExtract/wgsextract-cli/issues/1998)         |
| Reference/index inventory and guarded removal reuse the typed `ref/status`, `ref/list` and `ref/remove` operations; in-app downloads use a separate flow. | [#1999 · Reference inventory](https://github.com/WGSExtract/wgsextract-cli/issues/1999)          |
| Detailed aggregate job views (`GET /v1/jobs?detail=1` and data behind the mock `ui` field)                                                                | [#2000 · Detailed job list](https://github.com/WGSExtract/wgsextract-cli/issues/2000)            |
| Stable steps and measured/indeterminate SSE progress                                                                                                      | [#2001 · Structured job progress](https://github.com/WGSExtract/wgsextract-cli/issues/2001)      |
| Separate download lane with bytes, ETA, cancellation and partial resume                                                                                   | [#2002 · Download scheduler](https://github.com/WGSExtract/wgsextract-cli/issues/2002)           |
| Stable readiness/repair diagnostics                                                                                                                       | [#2003 · Repair hints](https://github.com/WGSExtract/wgsextract-cli/issues/2003)                 |
| Allowed-folder browsing for remote file selection                                                                                                         | [#2004 · Guarded directory browser](https://github.com/WGSExtract/wgsextract-cli/issues/2004)    |
| Verified conversion and separate guarded source removal                                                                                                   | [#2005 · Conversion verification](https://github.com/WGSExtract/wgsextract-cli/issues/2005)      |
| Form grouping, advanced fields and localization metadata                                                                                                  | [#2006 · Operation schema annotations](https://github.com/WGSExtract/wgsextract-cli/issues/2006) |

The mock design notes’ older “remote listener” gap is closed: the real
server can already opt into non-loopback with exact host/origin restrictions.
V2 phone pairing, approval and permission UI are separate from Phase 0 and
must not be treated as authorization to expose a desktop token.
