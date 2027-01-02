# WGS Extract — New UI

The New UI is the WGS Extract desktop interface built around a **Library of
people and their genome files**. It runs inside the same desktop app as the
Classic interface and talks to the same local WGS Extract job server, so both
see the same files, jobs and settings.

![The New UI Library: people in the sidebar, each person's files with their status, a running realignment, and notices for jobs and files that need attention](screenshot.png)

_The Library with the built-in demo data. People and files are fictional._

The New UI is the default interface unless Classic is selected in Settings or
via `--ui classic`. Switch with **Switch to classic** in the New UI's sidebar,
or **Switch to new** in Classic's. The choice is remembered for the next
launch, and running jobs keep going.

## What's in it

| Area                   | What you do there                                                                                                                                               |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Library**            | See every person and file, what each file is, and whether it's ready, being made or needs a fix. Review and apply fixes such as indexing or compressing a file. |
| **Person pages**       | Ancestral Roots (Admixture), coverage by chromosome, the person's files and results, and the tasks that suit their files.                                       |
| **Add files**          | Add genomes, raw reads, VCFs or DNA-test kit files. Files stay where they are; nothing is copied or uploaded.                                                   |
| **Jobs**               | Follow running and queued work. Each job shows who and which file it is for, why it is waiting, and a plain explanation with a fix when it fails.               |
| **Tasks**              | Find what you want to do and open its options, pre-run checks and copyable command.                                                                             |
| **Guided tasks**       | Step-by-step ancestry, lineage, relatedness, DNA-test file and conversion flows.                                                                                |
| **Reference genomes**  | Reference genomes your files align to, with needed-by-library hints, checks, indexing, and explicit download consent.                                           |
| **Reference data**     | Annotation databases, viewer tracks, VEP caches, and example datasets, with inline install, verify, and remove actions.                                         |
| **Installed programs** | Required and optional programs with inline install, remove, and health checks.                                                                                  |
| **Genome viewer**      | View alignments and variants in IGV.                                                                                                                            |
| **Learn**              | Short lessons and a glossary for readers without a biology background.                                                                                          |
| **Settings**           | Workspace folders, network and privacy, display, language, and job settings.                                                                                    |

The interface is available in English, German, French and Brazilian
Portuguese. It works on phones and narrow screens. When you open it from
another computer, files offer **View** or **Download** instead of local
folder actions.

## How it fits together

- A **Svelte 5 + Vite** single-page app in this folder (`gui/next`).
- The desktop app's Go daemon (`daemon/`, built as `wgsextractd`) serves the
  built app at `/next/` (default) and Classic at `/classic/`. Same-origin
  `/api/next/*` and `/v1/*` routes handle native jobs, library state, settings,
  and CLI operations.
- The Tauri shell (`gui/app/src-tauri`) packages both interfaces into one
  installed app.
- Default operations stay offline. Downloads and other network use are
  explicit opt-ins that say what is fetched from where.

More detail:

- [ARCHITECTURE.md](ARCHITECTURE.md): the framework decision, runtime and data
  flow.
- [COMPONENTS.md](COMPONENTS.md): the shell, design tokens and component
  conventions.
- [TOOLS.md](TOOLS.md): how the tool catalog maps to server operations.

## Develop

Requires Node `^22.13` or `>=24`. Run commands from the repository root.

```sh
npm --prefix gui/next ci --include=dev --include=optional

# Dev server with built-in demo data, at http://127.0.0.1:5173/next/
npm --prefix gui/next run dev

# Run the desktop app (builds Classic and the New UI first)
npm --prefix gui/app ci
npm --prefix gui/app run tauri:dev
```

Useful dev server options (`npm --prefix gui/next run dev -- <options>`):

| Option                              | Effect                                                       |
| ----------------------------------- | ------------------------------------------------------------ |
| `--port N`                          | Serve on another port.                                       |
| `--mock-speed N`                    | How fast demo jobs progress.                                 |
| `--mock-guided`, `--mock-tool-jobs` | Simulate guided-task and tool jobs.                          |
| `--api real --server-json PATH`     | Use a running `wgsextract serve` instead of demo data.       |
| `--library-edits`                   | Allow Library changes against a real server (loopback only). |

### Source layout

| Path                                               | Contents                                                     |
| -------------------------------------------------- | ------------------------------------------------------------ |
| `src/App.svelte`, `src/Sidebar.svelte`             | Shell, routing and navigation                                |
| `src/routes/`                                      | Library, person pages, Learn and remote access               |
| `src/jobs/`                                        | Jobs page, job results, failure advice                       |
| `src/tools/`, `src/guided/`                        | Tool forms, recipes and guided tasks                         |
| `src/settings/`, `src/references/`                 | Settings, Tools, setup, reference genomes and reference data |
| `src/coverage/`, `src/batch/`, `src/caller-batch/` | Coverage readers and multi-file runs                         |
| `src/styles/`                                      | Design tokens (`v2-tokens.css`) and shared styles            |
| `dev-mock/`                                        | Demo data and mock server for the dev preview                |
| `test-plans/`                                      | Declarative E2E scenario plans covering Classic fixtures     |
| `tests/`                                           | Unit tests (`*.test.ts`) and browser tests (`*.browser.mjs`) |

### Strings and translations

User-visible text lives in
`gui/resources/BuiltinStrings/strings.{en,de,fr,pt-BR}.toml`, under `next.*`
keys sorted in case-sensitive order. After editing translations, run from
`gui/`:

```sh
python tools/localization/lint_locales.py --update-source-hashes resources/BuiltinStrings
python tools/localization/lint_next_locales.py
```

### Checks

```sh
python gui/tools/tasks.py lint        # Prettier, type-aware ESLint, svelte-check, size and duplication checks, locales
npm --prefix gui/next run test        # unit tests
npm --prefix gui/next run test:browser         # browser tests in Chromium
npm --prefix gui/next run test:browser:webkit  # browser tests in WebKit
npm --prefix gui/next run test:plan -- --dry-run --plan test-plans/post-v063-mini-opt-in.json
just gui-ci                           # lint, tests and native Tauri checks; browser suites run separately
```

### E2E test-plan runner

Declarative JSON scenario plans under `gui/next/test-plans/` partially migrate the four
Classic fixture scenarios using current server operation names (`inspect`,
`qc/coverage`, `microarray/make`, `ref/get`, `data/get`, `qc/multiqc`, etc.).
Run them via `npm --prefix gui/next run test:plan -- <options>`:

- `--plan <path>` or `--all`: select one plan or all four shipped plans.
- `--dry-run`: validate schema, paths, overrides, step dependencies, and
  consent/network requirements without launching a browser or jobs. No files are
  written unless `--out` is explicitly supplied; then validation reports are written.
- `--mock` (default) or `--real`: drive Playwright against the bundled offline
  mock preview or a real `wgsextractd` + CLI desktop server (`--desktop-url` /
  `--url` required for real execution). Self-spawned real scenarios are rejected:
  isolated startup defers network consent, so download approval is unavailable.
  Configure consent through desktop Settings on the attached server first;
  `--allow-network` does not replace desktop consent.
- `--override <[plan-id:]key=value>`: override declared plan inputs globally or
  scoped to a specific plan ID (repeatable).
- `--allow-network`: required opt-in for plans that declare
  `requiresNetwork: true`. Offline execution is supported in mock mode only;
  real execution is refused without `--allow-network` because browser interception
  cannot constrain a desktop daemon's network access.
- `--out <dir>`: output folder strictly inside `out/` for `report.json` and
  per-step logs under `steps/` (defaults to `out/next-test-plans/`).

The hg19 fixture provides **partial Classic execution parity**. It submits both
coverage modes and both directions of BAM/CRAM conversion, as well as alignment,
trio analysis, mtDNA haplogroup analysis and BAM index removal. These steps check
the submitted inputs and wait for the corresponding jobs to succeed. Real trio
analysis needs separate parent VCFs (`trio_mother` and `trio_father`). Use a
disposable benchmark copy for the index-removal step. The plan also submits
custom-region extraction and the DELLY, FreeBayes and GATK jobs. It does not
replay every Classic action or check the contents of scientific outputs.
The mini reference has no confirmed genome build, so `call/all` and GATK run on
`vcf_region` (chromosome 20 by default); the plan sets ploidy 2 for `call/all`.
Real-server/CLI qualification remains open in #2205. A mock pass does not
validate scientific outputs.

The Linux browser lane replays all four plans against the offline mock. Its
download dialogs use a local fake; no external transfers are allowed. Nightly
and manual GUI CI runs retain the reports and step logs.

Jobs verification checks result links for the last submitted job ID of each
specified operation, retained across step boundaries; an empty Jobs page or a
missing expected job fails even if the operation completed through the API.
Plans that generate more jobs than the preview shows can expand the older jobs
list before checking the links.

Each shipped step opens its route directly, then checks that the path and query,
including tool and preset parameters, are unchanged after its content and job
assertions. This catches unexpected redirects; it does not test the links that
lead to the page. URL assertions with `exact: true` compare the whole path and
query; assertions without it retain substring matching.
The synthetic download fixtures mark references and datasets installed only
after their jobs succeed, not when consent is approved. These checks exercise
route stability and mock readiness, not real file availability or scientific output.

Use `presetParams` for a route or tool preset that has no editable control. The
runner still checks its value in the estimate and submission payloads. For a
destructive task, declare `dialogName` and `confirmName` together on
`submit-task` so the runner uses the named confirmation before checking the
submission.

See [gui/AGENTS.md](../AGENTS.md) and the repository's
[developer setup](../../docs/developer_setup.md) for contribution and testing
rules.
