# Settings

The **Settings** page (at the bottom of the sidebar) controls initial CLI setup,
appearance, language and network mode, bug reporting, and your workspace
location and `config.toml` preferences.

The app's version shows under its name at the top of the sidebar. It turns red
when it is out of date: when a newer release is available, and always in a
development run (a server started from a source checkout), which shows the
latest release's version followed by **Dev**.

## Desktop interface

Use **Switch to new** in the Classic sidebar or **Switch to classic** in the
New UI sidebar to switch without restarting the app. Running analysis jobs
keep going. The app remembers the interface you switch to. To change only the
next launch, use **Interface** in Settings. If the sidebar switch can't save
your preference, **Switch once** changes the current window only.

## Setup

The **Setup** card at the top of Settings installs and verifies the bundled
WGS Extract CLI and its core bioinformatics tools:

- **Run Setup / Rerun Setup:** Installs the locked WGS Extract CLI runtime into
  the app's data folder and verifies its core dependencies. You can cancel a
  running setup at any time. Setup needs a **Network mode** other than **Off**.
- **Check for app updates:** The first step. It shows the result of the
  desktop app's update check at startup, and rerunning setup checks again, so
  one click also tells you whether the app itself has an update. It shows
  **Off** when **Allow check for updates** is unchecked or **Network mode** is
  **Off**. The browser development server has no updater and shows
  **Unavailable**.
- **Step list:** Expands automatically before first setup, while setup is
  running, or if a step fails; collapses cleanly once setup succeeds (click the
  chevron to inspect steps anytime).
- **Open App Data Folder:** Opens the app's internal data folder
  (run logs and saved UI state) in Finder / File Explorer.
- **Network mode** (at the bottom of the card): **Automatic** (the default)
  uses Low on metered, constrained or unknown-cost connections, and Full
  otherwise. **Full** has no restrictions; **Low** asks before large downloads.
  **Off** is the one switch for all network activity, including the update
  checks at startup and during setup; a red **NETWORK OFF** badge shows while
  it is on.
- **Allow check for updates** (below Network mode): On by default; choosing
  **Not now** at first launch turns it off. It lets the app check GitHub for a
  newer version at launch and when setup runs, so you can use **Low** without
  update checks. **File → Check for Updates...** still works while it is off.
  It is greyed out and unchecked while Network mode is **Off**.

WGS Extract cannot run its commands until setup has completed once.

In the New UI, **Setup** uses the same locked installer as Classic. Check
installed tools without going online or choose **Run Setup** to allow the
listed downloads. Installation progress can be expanded and copied. If the
local job server fails to start, try **Retry**, **Open setup**, or
**View startup log**. An available app update appears below the sidebar name
and in **About** when **Allow update checks** is on and network access is allowed.

> **Windows note:** Setup installs Pixi tool environments under
> `%LOCALAPPDATA%\WGSExtractPixi` for the current Windows user account. If you
> switch Windows user accounts or delete that folder, rerun **Setup**.

## Standard UI Options (Appearance and Language)

Available in both Basic and Advanced mode, collapsed by default (click the
chevron to open it):

- **Language:** Defaults to **Use system default** (matching your OS language).
  You can switch explicitly among available languages; AI-translated locales are
  labeled clearly in the dropdown.
- **Icon Set:** Choose between **Bootstrap Icons** (crisp vector icons) and
  **Emoji** icons.
- **Color Theme:** Follow your OS (**System**), or force **Light** or **Dark**
  mode.
- **Web Font:** Choose the default system font priority or prefer **SF Pro**
  when available.
- **Use names in links** *(New UI, under Display)*: On by default. Includes
  people and file names alongside short IDs in local page addresses (for
  example, `/next/people/ada-lovelace-8dsaf2`). Turn it off when sharing
  screens or links so new page addresses and browser titles only use short IDs
  and generic person titles from that point on.

See [Privacy and network access](privacy.md).

## SSD working copies in the New UI

Under **Settings → Folders → SSD working copies**, choose a copy policy, an optional local SSD cache
folder, a size cap in GiB, and how long an unused copy may stay in the cache.
**Auto** makes a new copy only for whole-input parallel or multi-pass reads from
a detected slow drive, when the SSD has room for both the copy and the job.
A size cap of zero stops new copies and evicts existing copies once they are idle.

The list shows the source filename, size, last use, and current use status.
**Remove now** and **Remove all idle** show the count and total size before you
confirm. They skip copies that become busy and never remove originals.
Changing the cache folder switches the list to that folder; remove any unwanted
copies from the old cache before switching. Job details record the size and idle
limit of the copies used by that job.

## Job history in the New UI

Open **Settings → Jobs** to see how much space the CLI's saved job history
uses in MiB. Set a minimum number of finished jobs to keep and a storage
target in the same unit. The server applies these settings on its next
start. Recent jobs and protected records can exceed the target. Pruning
keeps output files, their result records, and interrupted jobs.

The Classic shell's recent actions and terminal tabs are a separate,
short list of local UI entries. Their limits don't delete CLI job history
or apply to the New UI's Jobs page.

## Report an Issue

Collapsed by default in both Basic and Advanced mode. Expand it when something
fails and you want to report a bug:

- **Last failed run:** Check this to report the most recent failed action rather
  than the most recent run overall.
- **Description:** Optional summary of what you expected to happen.
- **Preview Bug Report** shows the report offline. Choose **Redacted report**
  (the default) to hide identifying details, or **Full report (no redaction)**
  to keep the original names, paths, commands, errors, warnings and available
  log text. If the app cannot verify the log or has only part of it, the
  preview says so. Review either version for private information before sharing.
- **Open Bug Report on GitHub** offers the same choice and offline preview.
  Check the destination and fields in the GitHub draft. Opening the browser
  sends those fields to GitHub in the link, which may remain in browser
  history. You still have to submit the issue on GitHub to publish it.
- The draft may be shorter than the local report. Select and copy the local
  text before closing the preview if you want to keep it. The app does not
  save the report or attach files.
- In [Advanced mode](modes.md), you can change the title, log line count
  and maximum link length. For full reports, the line count affects only
  the GitHub draft.

In the New UI, open **Report issue** in the sidebar (`/next/report-issue`) to
prepare a problem report for the latest or last failed run. Use **Report options**
to add a description or change the draft settings before selecting **Preview report**.
**Copy report** copies the title and redacted text. **Open a prefilled GitHub issue**
asks separately before opening that draft on GitHub in your browser; it respects
the app’s Network mode and does not submit an issue. Under **Screenshots (optional)**,
you can capture a screen frame, paste from the clipboard (`Cmd+V` / `Ctrl+V`), or
attach PNG, JPEG, or WebP files locally, then copy or save them as PNG to add to
the GitHub issue form yourself — nothing is uploaded automatically.

## Users Workspace vs. Bundle Workspace

WGS Extract keeps your data and the app's internal files cleanly separated:

- **Users Workspace** (default `~/wgs-extract`, or `%USERPROFILE%\wgs-extract`
  on Windows): Holds `config.toml`, your **My Genomes** folder, **Reference
  Data**, **Reference Genomes**, and temporary/log folders. A standalone WGS
  Extract CLI shares this same folder and `config.toml`, so settings and
  libraries stay in sync.
- **Bundle Workspace** (in your OS Application Support / AppData folder): Holds
  the app's internal bundle copy, UI state, and session logs. You do not need to
  move it, and uninstalling removes it while keeping your Users Workspace unless
  you explicitly ask to delete it.

If `~/wgs-extract` already exists and belongs to something else, the app never
overwrites it — it chooses `~/wgs-extract-2` (or the next free name) instead.

## Remote access

**Allow signing in from other devices** is off by default. To use HTTPS,
first add these two paths to the `[server]` table in `config.toml`:

```toml
[server]
remote_tls_cert = "~/certs/fullchain.pem"
remote_tls_key = "~/certs/private.pem"
```

Use your own PEM certificate chain (server certificate first) and matching
unencrypted PEM private key. Keep the key outside shared folders and restrict
access to its owner. Relative paths start in the folder containing the active
`config.toml`. Restart the app, then enable remote access and set a password.
In **Settings → Remote access**, choose an `https://` address whose name or
IP address appears on the certificate. The other device must trust its issuer.
The desktop loopback listener does not change.

The app does not create, renew or watch certificates. Restart after changing
paths or replacing files. Turning remote access on or changing the password
also reloads the files. An invalid pair stops the remote listener from starting
and leaves any running listener unchanged. Remove both settings and restart to
use unencrypted HTTP (the default). Use Tailscale or a VPN for HTTP connections.

When moving from HTTP to HTTPS, change the remote access password to end
all previous sessions. Devices must sign in again over HTTPS. The app checks
certificate dates when it loads the files. If a certificate expires while the
app is running, it keeps serving that certificate until you reload it. Remote
access will not start with an expired certificate.

If you start `wgsextractd` manually, keep the default `--host 127.0.0.1`.
With `--host 0.0.0.0` or `--host ::`, the separate desktop port can also
accept remote sign-in over unencrypted HTTP, even when the remote port uses
HTTPS.

## Users Workspace Settings (`config.toml`)

Available in both Basic and Advanced mode, collapsed by default. The
**Users Workspace Settings** card starts with
the users workspace itself. **Current {{usersWorkspace}}** shows where it is;
use **Change {{usersWorkspace}}** to move it (for example, to a larger or
faster SSD):

1. Click **Choose...** (or edit the path) to select a new folder.
2. Click **Move** and confirm. Everything still inside the users workspace
   moves together, and paths inside `config.toml` update automatically.
   Folders you had already moved out of it stay where they are.
3. Click **Use Default** to move back to the default location if desired.

Below that, the card edits your shared `config.toml` directly (see the CLI
[Configuration reference](https://wgse.bio/wgsextract-cli/configuration.html) for every key):

- **Folder paths** (changing any folder asks **Move / Change Setting Only / Cancel**):
  - **Output Directory** (`output_directory`) — Advanced-only override; ignored in Basic mode so Basic runs always use the `WGSEv6/` folder beside each input. Left empty, it shows `{{inputs}}/WGSEv6` as a reminder of that default.
  - **My Genomes Library** (`mygenomes_library`)
  - **Reference Data Library** (`reference_library`)
  - **Reference Genome Library** (`reference_genome_library`)
  - **Temporary Directory** (`temp_directory`) — useful for placing large sorting/calling temp files on a fast scratch drive.
  - **Log Directory** (`log_dir`)
- **Behavior toggles:**
  - **Atomic outputs** (`atomic_outputs`) — writes main outputs to temporary names and renames atomically when finished.
  - **Keep awake** (`keep_awake`) — best-effort sleep prevention during long runs.
  - **Allow missing public-data downloads** (`allow_reference_downloads`, **off by default**) — lets CLI commands fetch missing public references/trees automatically without prompting. See [Privacy and network access](privacy.md) for the exact hosts and request metadata before enabling.

Next uses the shared CLI configuration for its Library. It includes your My
Genomes library and other folders allowed by the local CLI server, not your
whole home directory. To include a separate collection, choose **Settings →
Folders WGS Extract may read → Add a folder**. **Remove** takes the folder out
of `server_allowed_paths` in `config.toml` without deleting any files. Restart
the app to apply either change. Removing a folder does not revoke access
granted separately through another allowed parent folder or a built-in root.

In **Next → Settings → Folders**, use **Choose folder** beside a setting to
select the destination. Expand **Library and log folders** to see the My Genomes,
reference and log locations. **Move contents** uses the same mover as Classic:
it renames folders on the same volume and checks free space before copying
to another volume. **Change setting only** leaves the existing files in
place; restart the app to apply that change to the running CLI. **Check disk
use** measures the configured folders. Cloud and network filesystem warnings
are advisory. The users workspace has its own **Move** and **Use default**
controls; **Write outputs atomically** is under **Jobs**.

Per-command inputs, such as the reference genome or the input, mother and
father VCFs, are chosen on each command's own page. Haplogrep is part of the
installed CLI and needs no path.

### Choose drives for large runs

Set **Temporary Directory**, **Reference Data Library**, and **Reference Genome
Library** to folders on a fast local SSD with ample free space. Source BAM/CRAM
files and finished results can live on a slower external or network drive once
the temporary folder is on the SSD. If you leave **Temporary Directory** unset,
large jobs can write temporary files alongside the results.

Avoid active work in OneDrive, iCloud Drive (including Desktop and Documents if
synced), Dropbox, and Google Drive. Settings warns when a folder path looks
cloud-synced, but you can still save it. Copy completed files to the synced
folder after the run if you need them there.
