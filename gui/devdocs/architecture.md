# WGS Extract GUI Architecture

WGS Extract GUI pairs two TypeScript Web UIs (the default New UI in `gui/next`
and the Classic client in `gui/app/web/src/client`) with a local Go daemon
(`daemon/`, built as `wgsextractd`), packaged as a native desktop app for
Windows, macOS, and Linux with [Tauri](https://tauri.app).

## Runtime layers

1. **Shared TypeScript (`gui/app/shared/`)**: Bundle manifest types, UI mode
   filtering (`basic` vs `advanced`), localization tables, workspace path
   formatting, result-document parsing, generated server transport types, and
   documentation URL helpers.
2. **Local Go daemon (`daemon/`)**: Serves both the New UI (`/next/`, default)
   and Classic (`/classic/`) over an authenticated loopback socket
   (`127.0.0.1` with a per-launch token), loads and validates bundles against
   [`devdocs/schema/`](schema/), runs setup scripts and CLI actions, manages
   native jobs and event streams ([`daemon/internal/jobs/`](../../daemon/internal/jobs/)),
   checks prerequisites ([`prerequisites.md`](prerequisites.md)), and
   reads/writes `config.toml`. Packaged installers embed `wgsextractd` so end
   users do not need a separate Node or Go installation.
3. **Browser Web UIs (`gui/next/` and `gui/app/web/src/client/`)**: The Svelte
   New UI (`gui/next/`) is the default interface; the Classic client
   (`gui/app/web/src/client/`) renders bundle pages, forms, streaming terminal
   output, result cards, the built-in Genome Viewer (`igv.js`), and the offline
   Gene Page.
4. **Tauri desktop shell (`gui/app/web/packagers/tauri/`)**: Native window,
   application menus, native file/folder pickers, OS installers, and signed
   self-updates ([`distribution.md`](distribution.md)).

The app keeps two workspaces cleanly separated:

- **Users Workspace (`{{usersWorkspace}}`, default `~/wgs-extract`)**: Shared
  with the standalone CLI (`config.toml`, `mygenomes/`, Reference Data,
  Reference Genomes, temp/logs). Movable to another drive from Settings or
  library pages.
- **Bundle Workspace (`{{bundleWorkspace}}`)**: App-managed bundle copy, saved
  UI state, and run logs in the OS Application Support / LocalAppData folder.

## Reference build naming

Do not use `GRCh` or `HG` (`GRCh37`, `GRCh38`, `hg19`, `hg38`) as a **major
build** designation in the UI, reports, or exports; those name specific
reference models with distinct N regions, contig names, and mitochondrial
sequences. Use **Build 36** (`36`), **Build 37** (`37`), **Build 38** (`38`),
and **T2T CHM13** (or specific T2T builds like **T2T PR1**, **T2T HG002**).
See [`docs/terminology.md#reference-genomes`](../../docs/terminology.md#reference-genomes)
for the full four-part reference model rules, including why `18`/`19` are
reserved for Yoruba-mtDNA models rather than major build aliases.

## Privacy and network boundary

WGS Extract serves two audiences with different expectations:

- **CLI / automation / air-gapped users** expect a deterministic, strictly
  offline engine that never opens a socket unless explicitly instructed.
- **Casual (Basic mode) desktop users** expect a helpful app that tells them
  when updates exist and offers to download missing reference genomes, gene
  maps, or tools with a single click instead of leaving them stuck on a CLI
  error.

We resolve this tension with a **two-layer consent boundary** rather than
weakening the CLI's offline guarantees:

### Layer 1 — CLI back-end (`wgsextract`): strictly offline by default

- Ordinary analysis, inspection, and reporting commands **never** make network
  requests, never check for updates, and never install missing tools or data
  implicitly.
- Runtime Pixi launches always pass `--no-install --frozen`.
- Network access in the CLI happens *only* in:
  1. Explicit install/download subcommands (`tools get`, `ref get`, `data get bootstrap`, `data get gene-map`, `data get vep`, etc.); or
  2. Explicit opt-in flags/settings (`--download`, `--online`, `--remote-sizes`, or `allow_reference_downloads = true`).
- This contract keeps scripts, servers, MCP clients, and air-gapped machines
  safe by construction. See [`docs/privacy.md`](../../docs/privacy.md).

### Layer 2 — Desktop GUI front-end: helpful, transparent, and controllable

The desktop app sits *above* the CLI and invokes the CLI's explicit commands on
the user's behalf. On a fresh install, it makes no outbound requests before
the first-launch network choice. **OK** starts setup if needed in Full mode
and allows update checks. **Not now** opens **Settings** without
contacting an external server and holds back automatic startup activity until
the user runs setup. **Network mode** Off is the single switch that blocks all
network activity.
Automatic mode uses local OS signals to select Low for metered, constrained,
or unknown-cost connections. Low defers large automatic downloads; Off
blocks outbound operations. The effective mode is passed to the CLI.
After that choice, the app distinguishes four kinds of network activity:

| Tier | Policy | Examples |
| --- | --- | --- |
| **1. Automatic connections** | **Network mode** Off (**Settings → Setup**) blocks them. **Allow check for updates** (below it; Not now turns it off) gates the release checks, and **Not now** holds back automatic setup until the user runs setup. Setup downloads public files; launch checks fetch release metadata only. Neither sends sample data. See [GUI Privacy](../docs/privacy.md) for IP and HTTP-header visibility. | First-run setup after **OK**; app release checks at launch. Catalog update checks are planned, not automatic today. |
| **2. Interactive missing-prerequisite offers** | Never downloads silently. Before running an action (or opening the Gene Page), the GUI checks local prerequisites offline (`wgsextract tools needs`), stops if required public data is missing, and offers **Cancel / Continue / Install and Continue**. Downloading occurs only on click, via the CLI's explicit install command. | Missing CRAM reference genome; missing RefSeq `gene-map` on Gene Page; missing annotation database for a VCF annotation action. |
| **3. Explicit management & help actions** | Runs only when the user clicks an explicit button or link. | **Run Setup**, **Install / Download** on Reference Data / Reference Genomes / Tools, confirmed **Look up sizes**, **Open GitHub issue** (redacted & confirmed), clicking rendered documentation links (`https://wgse.bio/...`). |
| **4. Sample-derived network operations** | **Never default-on** in Basic or Advanced mode. Always requires explicit per-action user confirmation naming the destination host and the sample-derived data (paths/byte ranges) that will be transmitted. | Remote Genome Viewer (**Connect and view remote file**); remote alignment URLs (`reads realign --input https://...`); any future remote variant/position query. |

### Design rules for new GUI features

1. **Never bypass Layer 1 silently:** The GUI must never inject `--download` or
   flip `allow_reference_downloads = true` without explicit user consent.
2. **Gate automatic connections:** Before the first-launch choice, make no
   outbound requests. Afterward, honor the effective network mode for all
   activity and **Allow check for updates** for app release checks. Future catalog update checks must use metadata only and
   must not fetch the update itself.
3. **Never send sample metadata in update or catalog checks:** These checks
   must never include filenames, local paths, sample IDs, builds inferred from a
   user's BAM/VCF, or genomic coordinates.
4. **Clickable documentation links are user-initiated:** Error messages and
   terminal output may render `https://wgse.bio/wgsextract-cli/...` links so
   users can open formatted HTML help in one click, but the app never prefetches
   those pages in the background.
