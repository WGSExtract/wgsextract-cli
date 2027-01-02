# Privacy and network access (Desktop App)

Whole-genome data is deeply personal and uniquely identifying — for you and for
your biological relatives. **All genomic analysis in WGS Extract runs locally on
your computer.** Your FASTQ, BAM, CRAM, VCF, microarray files, genotypes, and
variant coordinates are never uploaded by default, and there is no analytics
tracking or usage telemetry.

This guide explains how the **WGS Extract desktop app** uses the network
and how it differs from the **CLI back-end**. It covers what external servers
can see when you check for updates or download public data, and how to run
completely offline.

For the full command-by-command audit of the CLI engine, see the
[CLI Privacy and network access guide](../../docs/privacy.md). For the
architectural contract between the app and the CLI, see
[Architecture — Privacy and network boundary](../devdocs/architecture.md#privacy-and-network-boundary).

## How the desktop app and CLI work together

The **CLI stays offline by default**. A network request needs an explicit
download or install command, a flag such as `--download`, or an applicable
opt-in in `config.toml`. The desktop app uses those options for you: when you
choose **Install and Continue**, for example, it can request the missing public
data without you typing a command. Haplogroup Analysis and the
**Generate Microarray files** page also offer a per-run download option that is off
by default. Neither choice turns on persistent CLI auto-downloads or
authorizes sending sample-derived data.

## Using the New UI from another computer

If you already have browser access to the app on your private network, open
**Library** or a saved result under **Jobs**. Choose **View** for reports,
images, PDFs and small text or data files. Choose **Download** for archives,
compressed genome files and other large or unsupported files. The other
available actions are in the file's menu. HTML reports open in an isolated
tab with scripts disabled, so interactive features may not work there.

These actions transfer files directly from the app to your browser and do not
upload them to an external service. Use a trusted, private connection: someone
with access to the app may be able to read the files it serves. Native pickers,
**Open**, and **Show in folder** are available on the computer running the app.
Where server paths are accepted, enter a path on that computer, not on the
device you're browsing from. Phone pairing is not available yet.

Job logs may include full file paths and run details, so read or save them on
the computer running the app. In the desktop app, **Download** opens a native
save dialog; choose a new filename rather than overwriting an existing file.

Never put the app's desktop address behind a reverse proxy. A proxy on this
computer that removes the `Forwarded` and `X-Forwarded-*` headers and rewrites
`Host` to `127.0.0.1` makes every browser that reaches it look like this
computer; nginx's default `proxy_pass` does both. The app can't tell the
difference. To use the app from another device, turn on **Settings → Remote
access** and open one of the addresses it lists. They point to a separate
remote listener that always asks for the password.

The remote listener uses plain HTTP by default, so connect through Tailscale
or a VPN on networks you don't control. You can [set up HTTPS with your own
certificate](settings.md#remote-access). Alternatively, run a TLS proxy on
this computer in front of the remote listener's port, never the desktop port.
Keep the browser's `Host` header, send `X-Forwarded-Proto: https`, and add
the proxy's host name to `server.allowed_hosts` in `config.toml`. The sign-in
cookie is then marked `Secure`.

## First launch and Network mode

On a fresh install, the app makes no outbound requests before your first
network choice. **OK** allows update checks and starts setup if it has never
run and the app is in **Full** mode. On a metered
connection, **Automatic** uses **Low**, so setup waits for you to start it and
confirm the downloads.
**Not now** opens **Settings** without contacting an external server. It
keeps the app offline at startup (no automatic setup) and turns off
**Allow check for updates**. WGS Extract cannot run its commands until setup
has run, so start setup yourself when you are ready; doing so counts as your
**OK** for automatic setup later. **Not now** does not block network activity
you start yourself.

**Network mode** (at the bottom of **Settings → Setup**) is the one switch for
all network activity. Choose **Off** to stop everything, including the update
checks at startup and during setup; a red **NETWORK OFF** badge shows while it
is on. To stop only the update checks, uncheck **Allow check for updates**
below it. Development builds without an updater key do not check for updates.
Upgrades from v0.9.0 or earlier keep their **Check for updates at launch**
choice; **Privacy mode** on reads as **Allow check for updates** unchecked.

## The four network tiers in the Desktop App

| Tier | Examples | Default | Can it send sample data? | How to control it |
| --- | --- | --- | --- | --- |
| **1. Automatic connections** | First-run setup downloads and app release checks at startup | **Off on a fresh install until you choose OK** | **Never** — downloads public files or sends version metadata, OS/arch, IP, and standard HTTP headers | **Low** defers large downloads; **Off** blocks network operations, including startup update checks |
| **2. Interactive prerequisite prompts** | Clicking **Install and Continue** when a command or [Gene Page](gene-page.md) reports a missing reference genome or Gene Map | **Asks before downloading** — never downloads silently | **Never** — fetches public reference files only | Click **Cancel** or **Continue** instead, or pre-install files beforehand |
| **3. Explicit management & help actions** | Running **Setup** manually, clicking **Install / Download** on [Reference Data](reference-data.md), [Reference Genomes](reference-genomes.md), or [Tools](tools.md), clicking **Look up sizes**, opening a documentation link, opening a YFull, HRAS, or FTDNA link from a haplogroup result, or clicking **Open GitHub issue** | **Off until you click** | **Yes, for confirmed bug reports and user-initiated haplogroup links.** Opening a GitHub draft sends the previewed fields to GitHub. Setup, downloads, size lookups and documentation links send no sample data. A haplogroup is sample-derived genetic information, and clicking a YFull, HRAS, or FTDNA link is an explicit user-initiated exception that sends the sample's inferred haplogroup (and only that) to `www.yfull.com`, `hras.yseq.net`, or `discover.familytreedna.com` | Only runs when you explicitly click the button or link; blocked when **Network mode** is **Off** |
| **4. Sample-derived remote features** | [Remote Genome Viewer](genome-viewer.md#view-files-on-a-remote-server) (**Connect and view remote file**), or realigning a remote `https://` alignment URL | **Always explicit opt-in** (off in Basic & Advanced) | **Yes** — sends requested file paths and genomic byte ranges to the server you chose | Never enabled by default; requires explicit per-action confirmation |

In Classic, **Report a Problem** defaults to a redacted report. A **Full report
(no redaction)** can include names, paths, commands, errors, warnings and log
text containing sample data or secrets. Check the offline preview in either
mode. The GitHub draft may be shorter than the local report. When you confirm
**Open in Browser**, GitHub receives the draft fields in the link, even if you
never submit the issue. The link can remain in browser history. No genome
files are attached. Submitting the issue makes it public.

[Open in gene.iobio](gene-page.md#open-in-geneiobio) also requires explicit
per-launch consent. It opens `gene.iobio.io` in your browser with the selected
gene symbol and build only. The site may send that link to its analytics
provider. WGS Extract does not send any sample files; if you choose files on
the site, it may expose them to iobio's servers through `waygate.iobio.io`.

## What external servers can see (IP address & metadata)

Even when **no DNA or sample information** leaves your computer, any internet
request naturally reveals basic network metadata to the host you connect to:

- Your **public IP address** (which can reveal approximate location or ISP)
- **Timing** of the request
- Standard **HTTP headers** (such as user-agent / platform)
- **Which public file, tool, or release** was requested (for example, checking
  whether a newer WGS Extract release exists, or downloading the public `hs38`
  reference genome or `ClinVar` release)

This applies to automatic update checks as well as manual downloads:

- **App update checks** contact the configured GitHub release / updater feed
  (`github.com` / GitHub CDN) to compare your installed app version and
  platform/architecture against the latest release. They never transmit sample
  filenames, file paths, or genomic data.
- **Planned Reference Data, Reference Genomes, and Tools update checks** follow
  the same rule: lightweight read-only metadata checks that report when a newer
  public database (such as ClinVar or yBrowse) or tool release is available,
  without downloading multi-gigabyte files until you explicitly click to update,
  and governed by the same **Network mode** setting in **Settings**.
- **Public downloads** contact the upstream publisher (such as GitHub releases,
  Pixi/Conda/PyPI registries, NCBI, UCSC, EBI/Ensembl, Broad/gnomAD, Zenodo,
  or yBrowse) or an audited WGS Extract mirror. See the complete destination
  table in [CLI Privacy — What goes where](../../docs/privacy.md#what-goes-where).
- **Documentation hot-links** (`https://wgse.bio/wgsextract-cli/...`) open in
  your web browser only when you click them. Your browser's own privacy settings
  apply.
- **Haplogroup result links** (**YFull**, **HRAS**, and **FTDNA**)
  appear only on Y-DNA and mtDNA haplogroup results and open in your web browser
  only when you click them (subject to **Network mode** and network consent).
  A haplogroup is sample-derived genetic information: clicking one of these
  links is a user-initiated exception that sends the sample's inferred
  haplogroup (for Y-DNA, the terminal branch marker when available) — and only
  that — in the URL to `www.yfull.com`
  (`https://www.yfull.com/tree/<haplogroup>/` for YTree or
  `https://www.yfull.com/mtree/<haplogroup>/` for MTree), `hras.yseq.net`
  (`https://hras.yseq.net/?dna_type=y|mt&hg=<haplogroup>`), or
  `discover.familytreedna.com`
  (`https://discover.familytreedna.com/y-dna/<haplogroup>/classic` or
  `https://discover.familytreedna.com/mtdna/<haplogroup>/tree`). Each button
  discloses the destination host and haplogroup before you click. Nothing is
  fetched in the background, and no sample name, file path, or variant data is
  sent. Your browser's own privacy settings apply once the page opens.

## Local-only guarantees

- **Loopback-only app communication:** The desktop window and its local Node
  backend communicate strictly over authenticated `127.0.0.1` loopback sockets
  on your computer.
- **Self-contained reports and cards:** HTML result cards and personal reports
  do not load remote scripts, fonts, or images automatically.
- **No silent `allow_reference_downloads`:** On [Settings](settings.md)
  (**Users Workspace Settings**), **Allow missing public-data
  downloads** is **off by default** and stays off unless you explicitly enable
  it.
- **No automatic remote size probes:** Opening [Reference Genomes](reference-genomes.md)
  uses local catalog metadata and cached sizes only; remote size lookup runs
  only if you explicitly invoke and confirm **Look up sizes**.
- **Local Genome Viewer & Gene Page:** Both run offline against files on your
  machine. The optional remote Genome Viewer never connects without your
  explicit connection and transfer confirmation, keeps your server token out of
  browser-delivered data, and enforces HTTPS certificate validation.
- **Optional name-free links (`Use names in links`):** In the New UI,
  [Settings](settings.md#standard-ui-options-appearance-and-language) includes
  **Use names in links** under **Display** (on by default). Turn it off when
  sharing screens or links so new local page addresses use short opaque IDs
  instead of people or file names, and person pages use a generic browser title
  from that point on. The local server does not log request paths and sets
  `Referrer-Policy: no-referrer` on every response.

## Network mode

**Network mode** in **Settings → Setup** defaults to
**Automatic**, which switches to **Low** when macOS reports a constrained
or expensive path, Windows reports a metered or roaming profile, or
NetworkManager reports a metered active connection on Linux. Detection reads
local operating-system information; it sends no requests. If the cost cannot
be detected, Automatic uses **Low** so setup and large updates still wait for
confirmation. This includes the macOS browser development launcher, which
does not have the native Tauri helper.

- **Full** (Automatic on an unrestricted connection) has no restrictions.
- **Low** skips automatic setup and update downloads. The small update check
  at launch still runs while **Allow check for updates** is checked. Start setup yourself to confirm its downloads, or
  choose Full to run other CLI operations that Low refuses as bulk transfers.
- **Off** blocks CLI transfers, setup downloads, app update checks and
  downloads, and remote viewer connections. Local analysis still works.

The app passes the effective mode to the CLI for each new command, overriding
the CLI's `network_mode` setting for commands run from the app. Changing the
mode or connection does not cancel transfers already in progress.

## How to run completely offline

If you work in an air-gapped environment or want **zero** outbound network
traffic — including no IP-visible update checks:

1. Choose **Not now** at first launch, then set **Network mode** to **Off** in
   **Settings → Setup** (the red **NETWORK OFF** badge confirms
   it). Avoid opening external links in your browser.
2. Keep **Allow missing public-data downloads** turned **off** in
   **Settings → Users Workspace Settings** (this is already the default).
3. Pre-install the tools, reference genomes, and reference data you need while
   online (using **Setup**, **Tools**, **Reference Genomes**, and **Reference
   Data**).
4. Optionally verify readiness before disconnecting by running
   `wgsextract tools ready -- <command ...>` in a terminal — it checks every
   tool, genome, index, and database completely offline. See
   [Checking a run before going offline](../../docs/privacy.md#checking-a-run-before-going-offline).
