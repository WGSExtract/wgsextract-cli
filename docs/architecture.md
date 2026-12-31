# WGS Extract Architecture

This document records the system-wide structure, runtime boundaries, and key
design decisions of WGS Extract. It is the architectural companion to
[Terminology rules](terminology.md) and the [AI-isms ban list](ai-isms.md).

Detailed guides for individual subsystems live alongside their code:
[GUI Architecture](../gui/devdocs/architecture.md),
[Next UI Architecture](../gui/next/ARCHITECTURE.md),
[Central Policy Group](../policy/README.md),
[Server mode](server.md),
[Output contracts](output-contracts.md), and
[Native aligner rebuilds](../native/README.md).

## System overview

WGS Extract is a local-first genomics analysis platform packaged in one
repository. Every interface — command line, Python API, local HTTP/MCP server,
and desktop app — executes through the same offline-by-default Python engine and
the same central policy rules.

```text
+-----------------------------------------------------------------------------+
|  Desktop Shell (Tauri / Rust)               gui/app/web/packagers/tauri/    |
|  Native window, menus, OS pickers, network-cost probes, signed updater      |
+--------------------------------------+--------------------------------------+
                                       | embeds / launches
                                       v
+-----------------------------------------------------------------------------+
|  Web Frontends                                                              |
|  - New UI (default): Svelte 5 + Vite (/next/)         gui/next/             |
|  - Classic UI: bundle-driven Web UI (/classic/)       gui/app/web/src/client|
|  - Shared TS: types, i18n, policy bundle, contracts   gui/app/shared/       |
+--------------------------------------+--------------------------------------+
                                       | same-origin HTTP + SSE (shell token)
                                       v
+-----------------------------------------------------------------------------+
|  Desktop Daemon (wgsextractd / Go)                    daemon/               |
|  Serves UI assets, supervises CLI job server, manages library & viewer,     |
|  enforces path confinement, network-cost checks, and central policy         |
+--------------------------------------+--------------------------------------+
                                       | loopback HTTP + bearer token (in memory)
                                       v
+-----------------------------------------------------------------------------+
|  Core Engine & CLI (wgsextract / Python)              src/wgsextract_cli/   |
|  - CLI parser & dispatcher (cli/, commands/)                                |
|  - Typed Python API & operation specs (api/)                                |
|  - Local HTTP/JSON & MCP server (server/)                                   |
|  - Domain logic, manifests, step resume, path/output resolvers (core/)      |
+--------------------------------------+--------------------------------------+
                                       | subprocesses (locked Pixi --no-install --frozen)
                                       v
+-----------------------------------------------------------------------------+
|  Bioinformatics Tools & Native Rebuilds               pixi.toml, native/    |
|  samtools, bcftools, minimap2, bwa, GATK, DeepVariant, VEP, Clair3, etc.    |
|  Optional exact-parity native rebuilds (wgse-bwa*, wgse-minimap2, CUDA/Metal)|
+-----------------------------------------------------------------------------+

Cross-cutting contracts:
  policy/     Canonical safety, clinical, licence, privacy & limit rules
              (embedded identically in Python, Go, and TypeScript)
  contracts/  Output contract tiers and immutable release baselines
```

## Runtime layers

1. **Core engine, CLI, and local server (`src/wgsextract_cli/`):**
   Python package exposing the `wgsextract` CLI, typed Python API, and
   `wgsextract serve` (loopback HTTP/JSON and MCP). All scientific pipelines,
   reference lookups, workspace management, step journals, and structured result
   manifests are implemented here.
2. **Bioinformatics toolchain and native rebuilds (`pixi.toml`, `native/`, `packaging/`):**
   External tools are pinned in `pixi.lock` and invoked without implicit
   network resolution. Optional native rebuilds in `native/` (`wgse-bwa`,
   `wgse-bwa-mem2`, `wgse-bwa-mem3`, `wgse-minimap2`, `wgse-deepvariant`, and
   CUDA/NEON PairHMM sidecars) accelerate alignment and calling while preserving
   exact output parity with their pinned upstream versions.
3. **Desktop daemon (`daemon/`, binary `wgsextractd`):**
   A Go HTTP backend that replaced the earlier Node server. It serves the New UI
   and Classic UI assets, supervises the Python CLI job server, exposes local
   library, disk-inventory, and genome-viewer endpoints, enforces path
   confinement and OS network-cost policies, and keeps the CLI bearer token out
   of the browser layer.
4. **Desktop web frontends (`gui/next/`, `gui/app/`):**
   - **New UI (`gui/next/`):** Svelte 5 + Vite application served under `/next/`
     (the default UI unless the saved setting selects `classic`). It organizes
     work around the Library, builds forms from the CLI's JSON Schema operation
     specs, and tracks jobs through the daemon bridge.
   - **Classic UI (`gui/app/web/src/client/`):** Legacy bundle/page-driven Web
     UI served under `/classic/`, sharing common TypeScript modules in
     `gui/app/shared/`.
5. **Desktop shell (`gui/app/web/packagers/tauri/`):**
   Rust/Tauri wrapper responsible for native windows, application menus,
   OS file/folder pickers, trash/uninstall helpers, OS metered-network checks,
   and signed self-updates. Reusable application logic stays in the Go daemon,
   shared TypeScript, or Python engine rather than in Rust.

## Repository layout

| Path | Language / format | Responsibility |
| --- | --- | --- |
| `src/wgsextract_cli/` | Python | Core CLI, typed Python API, local HTTP/MCP server, domain pipelines, and bundled schemas/assets |
| `daemon/` | Go | `wgsextractd` local backend for the desktop app (UI serving, job server supervision, library, viewer, auth, confinement, policy) |
| `gui/next/` | TypeScript / Svelte 5 | Default New UI web application |
| `gui/app/` | TypeScript / Rust | Classic UI client, shared TypeScript (`shared/`), and Tauri desktop shell (`web/packagers/tauri/`) |
| `native/` | C / C++ / CUDA / Metal | Exact-parity native aligner/caller rebuilds and upstream source pin manifest (`upstream.toml`) |
| `policy/` | JSON / JSON Schema | Single source of truth for safety, clinical, licence, consent, privacy-redaction, and limit rules |
| `contracts/` | JSON | Output contract tier registry (`output-contracts.json`) and immutable release baselines (`baselines/`) |
| `packaging/` | Conda / Pixi / scripts | Platform-specific tool recipes (Windows x86-64, Linux ARM64, GKL/PairHMM, installers) |
| `docs/` | Markdown | CLI, API, server, workflow, and contributor documentation |
| `site_src/` | Markdown / TOML | Static website sources rendered by `scripts/build_site.py` into gitignored `site/` |
| `scripts/` | Python | Build, code generation, contract verification, terminology/policy lints, and CI routing utilities |
| `tests/` | Python | Unit, integration, contract, and regression test suites |

### Python package structure (`src/wgsextract_cli/`)

| Package | Role |
| --- | --- |
| `main.py` | Process entrypoint: file-descriptor limits, stdio encoding, workspace lease, config load, lazy parser setup, signal/parent monitoring, run logging |
| `cli/` | Argument parsing (`parser.py`), command dispatch (`dispatch.py`), help rendering, exit-code mapping, and online-only preflight hooks |
| `commands/` | CLI subcommand implementations grouped by domain (`reads`/alignment, `call`, `vcf`, `annotate`, `microarray`, `lineage`, `ancestry`, `health`, `qc`, `consensus`, `cohort`, `ref`, `library`, `report`, `serve`, `workflow`) |
| `api/` | Typed Python API (`*Params` dataclasses, operation specs, UI schema annotations, and shared runtime helpers) consumed directly by Python callers and exposed by `server/` |
| `core/` | Reusable domain services: configuration (`config.py`), structured results (`results.py`, `result_schema.py`), output location resolver (`output_location.py`), step journals, sample workspace, genome library, reference library, resource budgets, process registry, atomic writes, and network policy |
| `server/` | Loopback HTTP/JSON and MCP server (`wgsextract serve`), path guard (`path_guard.py`), preflight checks, OpenAPI/op discovery, job lifecycle, and download-plan approval |
| `policy/` | Python loader and typed helpers for the Central Policy Group |
| `ydna/` | Y-DNA haplogroup tree, yBrowse, and Y-STR domain modules |
| `assets/` | Generated JSON Schemas (`assets/schemas/`), bundled policy files, and static runtime data shipped in the wheel |

### Go daemon structure (`daemon/internal/`)

| Package | Role |
| --- | --- |
| `server/` | HTTP router, UI asset serving (`/next/`, `/classic/`), API bridges, artifact saving, probe caching, and remote-listener guards |
| `jobs/`, `jobserver/`, `runner/` | Python CLI job-server supervision (`wgsextract --parent-pid PID serve --ready-json`), job tracking, log streaming, and fallback execution |
| `library/` | My Genomes catalog scanning, person/file indexing, coverage summaries, and workspace operations |
| `viewer/`, `hts/` | Local indexed BAM/CRAM/VCF byte-range serving and consented remote viewer proxying for the built-in genome viewer |
| `auth/`, `confined/` | Per-launch token authentication, origin checks, and confined filesystem access |
| `policy/` | Go loader and embedded mirror (`policy/embedded/`) of the Central Policy Group with zero untyped `map[string]any` |
| `dataless/` | OS detection of cloud-placeholder / online-only files (macOS/Windows) to avoid triggering silent downloads |
| `netcost/` | OS metered/constrained network detection |
| `mcp/`, `classic/`, `opener/` | MCP integration, Classic bundle localization/compat, and local file/folder opening |

## Key design decisions

### 1. Single typed operation surface across CLI, Python API, HTTP, and MCP

Every supported operation is defined once with typed parameters (`*Params`) and
structured metadata in `src/wgsextract_cli/api/`. The CLI dispatcher, Python
API, HTTP/JSON endpoints (`POST /v1/ops/{op}`), MCP tool definitions, and New
UI schema-driven forms (`GET /v1/ops[/{op}]`) all derive from this single
definition.

- **Why:** Prevents parameter, default, and validation drift across interfaces.
  UI layout hints (`x-ui-group`, `x-ui-advanced`) stay presentational and never
  alter CLI validation or scientific defaults.
- **Details:** [Server mode](server.md), [Next UI Architecture](../gui/next/ARCHITECTURE.md#forms-routes-and-locale).

### 2. Offline-by-default engine with a two-layer consent boundary

WGS Extract serves both air-gapped/automated CLI users and casual desktop users
without weakening offline guarantees:

- **Layer 1 (CLI, Python API, local server):** Strictly offline by default.
  Analysis, inspection, and reporting commands never open outbound sockets,
  never check for updates, and never install tools or data implicitly. Pixi
  subprocesses always run with `--no-install --frozen`. Network access requires
  an explicit download/install subcommand or an explicit opt-in flag/setting
  (`--download`, `--network`, etc.). Downloading public reference data is gated
  separately from sending any sample-derived information.
- **Layer 2 (Desktop app):** Makes zero outbound requests before the user's
  first-launch network choice. Afterward it separates network activity into four
  tiers — automatic checks (gated by `network_mode` and the update toggle),
  interactive missing-prerequisite offers (offline preflight followed by explicit
  click), explicit management actions, and per-action confirmed sample-derived
  operations naming both the destination host and transmitted data.
- **Details:** [Privacy and network access](privacy.md),
  [GUI Architecture — Privacy and network boundary](../gui/devdocs/architecture.md#privacy-and-network-boundary).

### 3. Central Policy Group with cross-layer parity

All safety, clinical disclaimer, licence, consent-version, network-allowlist,
privacy-redaction, and resource-limit rules live in one canonical directory
(`policy/`) validated by `policy/schemas/policy.1.schema.json`. Feature code
must not scatter policy strings, disclaimers, or limits across individual
modules.

- **Deterministic offline resolution:** Every runtime resolves `(region, locale)`
  from `policy/defaults/*.json` -> `policy/regions/<region>.json` ->
  `policy/locales/<locale>.json` using explicit `policy_region` or the local OS
  locale tag (never GeoIP).
- **Verified parity:** Python (`src/wgsextract_cli/policy/`), Go
  (`daemon/internal/policy/`), and TypeScript (`gui/app/shared/policy.ts`)
  compute an RFC 8785 / JCS canonical SHA-256 digest of the resolved snapshot
  and verify byte-for-byte agreement in tests.
- **Enforcement:** `scripts/check_policy_scatter.py` fails CI if new policy
  patterns are introduced outside the central group. Substantive policy
  changes require explicit owner review.
- **Details:** [Central Policy Group](../policy/README.md).

### 4. Output location rules and lab-original immutability

Lab originals are treated as read-only inputs and are never overwritten or moved
(only required sidecar indexes such as `.bai`, `.crai`, or `.tbi` may be created
beside them).

- **Default destination:** With no explicit output folder, results go into
  `WGSEv6/` inside the folder holding the primary input (reusing an existing
  `WGSEv6/` or legacy `wgse/`). Explicit `--outdir` overrides Settings
  `output_directory`, which overrides the default. All interfaces use the shared
  resolver in `src/wgsextract_cli/core/output_location.py`.
- **Refusal over silent diversion:** If the destination is unwritable or outside
  the server's allowed folders, the run fails with a structured error
  (`path_not_allowed` or `output_not_writable`) rather than silently redirecting
  outputs into a workspace directory.
- **Workspace separation:** The desktop app separates the movable
  `{{usersWorkspace}}` (shared with the CLI: `config.toml`, `mygenomes/`,
  reference data and genomes, temp/logs) from the OS-managed
  `{{bundleWorkspace}}` (app state and run logs).
- **Details:** [Output location rules](standards/output-locations.md).

### 5. Versioned result manifests and three-tier output contracts

Commands describe every run in a structured `wgsextract.result/1` JSON document
(written atomically to `manifests/<output>.manifest.json`, printed via `--json`,
or written to `--result-file`) so downstream scripts, the desktop app, and MCP
clients never scrape terminal logs.

- **Single writer source:** The JSON Schema
  (`src/wgsextract_cli/assets/schemas/wgsextract.result.1.schema.json`) and the
  TypeScript record definitions
  (`gui/app/shared/generated/result-records.ts`) are generated directly from the
  Python writer dataclasses in `src/wgsextract_cli/core/results.py`.
- **Three stability tiers:** `contracts/output-contracts.json` classifies every
  document, field, and output role as `stable`, `experimental`, or `internal`,
  checked offline against immutable release baselines in `contracts/baselines/`.
  Scientific fields (haplogroups, sex, ancestry, confidence labels) cannot be
  promoted to `stable` without linked validation evidence in the repository.
- **Details:** [Result manifests](result-manifest.md), [Output contracts](output-contracts.md).

### 6. Step-level resumability and artifact auto-reuse

Commands and intermediate pipeline steps must check their inputs against
existing manifest-validated outputs and intermediate artifacts and avoid
recomputing whenever a valid result already exists:

- **Command-level auto-reuse:** Repeating an action with unchanged inputs,
  reference, and settings reuses the existing validated output and displays its
  result card unless the user explicitly forces a rerun (`--force`).
- **Intermediate artifact reuse:** Multi-step and downstream commands (such as
  `consensus cfasta`, `ancestry admixture`, and `microarray make`) check for
  manifest-verified intermediate files (e.g., a sample's gVCF or whole-genome
  consensus FASTA `.cfa.gz`) matching the exact source input fingerprint and
  reference genome, and start from the fastest validated intermediate instead
  of re-calling from a BAM/CRAM.
- **Step-level integrity journaling:** Multi-hour pipelines (`reads realign`,
  `call small --caller deepvariant`, `workflow run`, `annotate chain`) record
  each completed step in an internal JSON journal (`wgsextract.steps/1`). Each
  step key hashes output-affecting settings, tool versions, and step version
  while excluding non-semantic execution parameters (`--threads`, memory
  limits) so runs can resume cleanly with different hardware budgets. A step is
  skipped on rerun only when its key, all inputs (verified by size and full or
  sampled digest), and all outputs match; otherwise that step and its
  downstream dependents re-execute.
- **Details:** [Resuming long workflows](step-resume.md).

### 7. Sample workspace, My Genomes catalog, and online-only protection

- **Catalog by reference:** `mygenomes/` stores one subfolder per person
  (`genome-config.toml` for primary files and file lists, `wgsextract.sample.toml`
  for cached sample facts such as sex, sequencing platform, reference build, and
  read depth with provenance). Lab files remain in their original locations.
- **No accidental cloud hydration:** Library scans and CLI preflight checks
  inspect filesystem metadata (`daemon/internal/dataless/`,
  `src/wgsextract_cli/cli/online_only.py`) and refuse or skip cloud-placeholder
  files on macOS and Windows rather than triggering silent downloads.
- **Details:** [My Genomes library](mygenomes.md), [Sample workspace](sample-workspace.md).

### 8. Local security model and credential isolation

Because WGS Extract runs local analyses with the user's filesystem permissions,
all local servers are hardened against browser-based and path-traversal attacks:

- **Loopback & token auth:** `wgsextract serve` and `wgsextractd` bind to
  loopback (`127.0.0.1`) by default, issue fresh per-launch bearer tokens, write
  discovery files atomically with mode `0600`, and validate `Host` and `Origin`
  headers to block DNS rebinding and cross-site requests.
- **Credential boundary:** In desktop mode, `wgsextractd` holds the Python CLI
  bearer token strictly in memory and forwards allowlisted requests over a
  same-origin bridge. The webview never receives the CLI token; genome-viewer
  byte streaming uses a separate restricted session.
- **Path confinement & destructive opt-in:** Server path guards require absolute
  paths, reject `..` traversal, network/UNC/device paths (`\\host\share`,
  `//host/share`, `\\?\...`), and symlinks resolving outside allowed folders,
  and re-check destinations before execution. Commands that delete user or
  reference data require explicit `--allow-destructive` opt-in.
- **Details:** [Server mode — Security](server.md#security).

### 9. Configuration, locked toolchains, and exact-parity native rebuilds

- **Configuration model:** Persistent settings live in `config.toml`; per-run
  overrides use CLI flags rather than new environment variables. Basic mode in
  the desktop app ignores Advanced-only overrides without mutating saved
  `config.toml` defaults.
- **Locked environments:** Runtime tools are locked in `pixi.toml` /
  `pixi.lock`. External tools are validated in place without silently installing
  them for users.
- **Native acceleration with upstream parity:** Custom builds in `native/`
  (`wgse-bwa`, `wgse-bwa-mem2`, `wgse-bwa-mem3`, `wgse-minimap2`,
  `wgse-deepvariant`, PairHMM sidecars) pin exact upstream sources in
  `native/upstream.toml` and preserve identical alignment outputs (recording
  only `-wgse-<version>` in `@PG`).
- **Details:** [Native aligner rebuilds](../native/README.md),
  [Hardware and acceleration](hardware.md).

### 10. Exact reference-genome identity

Reference models are tracked by four distinct parts — major build, minor class,
mitochondrial model, and chromosome naming convention — rather than treating
distinct assemblies such as GRCh37 and hg19 (or GRCh38 and hg38) as synonyms.
See [Terminology rules — Reference genomes](terminology.md#reference-genomes)
and [Reference genomes](reference-genomes.md).

## Primary execution flows

### CLI invocation

```text
wgsextract <command> [flags]
  -> main.py: raise fd limits, acquire workspace lease, load config.toml
  -> cli/parser.py: lazy subcommand parse
  -> cli/dispatch.py:
       1. resolve --genome / sample workspace & output location
       2. check platform support, online-only files, network mode, and policy
       3. execute command via api/ + core/ + Pixi/native tools
       4. write atomic outputs, wgsextract.result/1 manifest, and run log
```

### Desktop app job submission

```text
User action in New UI (/next/) or Classic UI (/classic/)
  -> desktopFetch() with per-launch shell credential (same-origin)
  -> wgsextractd (Go daemon):
       1. verify auth, origin, confined paths, and network-cost policy
       2. ensure supervised `wgsextract --parent-pid PID serve --ready-json` is running
       3. attach in-memory CLI bearer token and POST /v1/ops/{op} on loopback
  -> Python server worker executes operation, emits SSE progress & result manifest
  -> wgsextractd streams events/logs back to UI and refreshes library snapshots
```

## Architectural verification checks

The repository enforces its architectural boundaries with offline automated
checks run in pre-commit and CI:

| Check | Command | Enforces |
| --- | --- | --- |
| Output contracts | `python scripts/output_contracts.py check` | Schema/role compatibility against pinned release baselines and scientific validation links |
| Generated schemas & TS contracts | `python scripts/gen_output_schemas.py --check` and `python scripts/gen_server_contracts.py --check` | No drift between `core/results.py`, bundled JSON Schemas, and `gui/app/shared/generated/` |
| Central policy parity & scatter | `python scripts/check_policy_scatter.py` and `node gui/app/scripts/build-policy-bundle.mjs --check` | Policy rules stay inside `policy/` and stay synced across Python, Go, and TypeScript |
| Terminology & AI-isms | `python scripts/check_terminology.py` | Enforces [Terminology rules](terminology.md) and [AI-isms ban list](ai-isms.md) across GUI, CLI, docs, and site |
| Native upstream pins | `python scripts/ci_native_upstream.py` | `native/upstream.toml` matches platform build recipes |
| Documentation & site sources | `python scripts/validate_site_sources.py` | Valid site front matter, abbreviations, and doc links |

## Related documentation

| Document | Focus |
| --- | --- |
| [Terminology rules](terminology.md) | User-facing vocabulary and reference-genome naming |
| [AI-isms ban list](ai-isms.md) | Banned phrasing and UI anti-patterns |
| [Central Policy Group](../policy/README.md) | Policy JSON layout, resolution cascade, and owner-approval gate |
| [Output location rules](standards/output-locations.md) | Default `WGSEv6/` placement, overrides, and refusal rules |
| [Output contracts](output-contracts.md) | Three-tier stability guarantees and baseline pinning |
| [Result manifests](result-manifest.md) | `wgsextract.result/1` schema, `--json`, and exit codes |
| [Privacy and network access](privacy.md) | CLI offline guarantees, `network_mode`, and opt-in flags |
| [Server mode](server.md) | HTTP/JSON API, MCP, and local security model |
| [Resuming long workflows](step-resume.md) | `wgsextract.steps/1` journaling and integrity checks |
| [My Genomes library](mygenomes.md) & [Sample workspace](sample-workspace.md) | Tester catalog and cached sample facts |
| [GUI Architecture](../gui/devdocs/architecture.md) & [Next UI Architecture](../gui/next/ARCHITECTURE.md) | Desktop frontend layers, privacy tiers, and Svelte 5 design |
| [Native aligner rebuilds](../native/README.md) | Native ARM64/CUDA/Metal tool builds and parity guarantees |
