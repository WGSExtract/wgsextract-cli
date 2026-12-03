# WGS Extract UI mockups

Interactive HTML mockups, a design system and an icon set for a redesigned
WGS Extract app: one client of the `wgsextract serve` API that works as the
desktop app and on phones and tablets. **Status: exploration for review. This
is not shipping code**; nothing here is used by `gui/app` or the CLI.

The reasoning (what’s wrong today, personas, the three directions, the
screen → API mapping, remote-access security, the build plan) is in
[DESIGN.md](DESIGN.md).

## Open it

**Online, nothing to install:**
<https://wgsextract.github.io/wgsextract-cli/app/mockups/> (published by the
GitHub Pages workflow from `main`). There, notes are saved in your browser:
Export the JSON from the Notes panel and commit it to
`gui/mockups/feedback/`, or open the mockups locally (below) to save notes
straight into the repo. Notes already committed are shown on the published
pages too.

**Locally:**

```sh
just mockups                        # from anywhere in the repo
python3 gui/mockups/serve.py        # the same, without just
python3 gui/mockups/serve.py --open # and open the browser
```

It prints an address such as `http://127.0.0.1:8765/` (the first free port
from 8765; `--port` picks one). `serve.py` needs only Python 3.9+ and its
standard library, no other installs.

You can also open `index.html` straight from disk. Everything works except
saving notes to the repo: they stay in that browser (see below).

## Versions

The design is kept as versions through time: **v1** is Direction C of the
first exploration (`directions/c/`), **v2** is the redesign in `versions/v2/`
(what changed and why: [DESIGN.md §11](DESIGN.md#11-version-2-people-first)).
On any screen, the **v1 / v2** switch in the top bar opens the same screen in
the other version; **Compare** (`compare.html`) shows two versions side by
side, at desktop or phone width, light or dark, and its URL can be shared.
The index lists every version with its screens.

To add v3: copy the pages you change into `versions/v3/` with their own
stylesheet and shell (`shared/shells/v3.js`), add an entry to `list` in
`shared/versions.js` naming each screen's file, and it appears in the switch,
in Compare and on the index. Screens share a key across versions (`home`,
`person`, `dna-test`, …), so a version may drop a screen or add a new one.

### v2 is interactive

v2 behaves like the app with a pretend computer behind it; every change is
kept in this browser until you reset it.

- **Proposed download manager:** downloads run beside the single analysis
  job, up to three at once sharing the connection. The Jobs page separates
  the two lanes. This is not real-server behaviour yet; see
  [MOCK_API.md](MOCK_API.md#proposed-an-independent-download-manager).
- **Tool pages** (`tools.html`, `tool-*.html`) are drawn from one definition
  per tool in `shared/shells/v2/tools-*.js`, and they speak the server's API.
  Each field is a parameter of the operation's `Params`; its control, choices
  and default come from `shared/data/api-schema.js`, which
  `pixi run -e dev python gui/mockups/build_api_schema.py` generates from the server's
  OpenAPI document and the current CLI parser. Use `--check` to verify the
  snapshot after API changes. A run is one or more `POST /v1/ops/{op}`
  requests, and the command line beside it is derived from those requests.
  Changing an option, the file or the computer recomputes the requests, the
  time, memory and disk, and the checks before it starts. Documented rates come from `docs/hardware.md` and
  `docs/resource_estimates.md` and are noted where they are used; without a
  measured rate a page says what the CLI's help says ("minutes on a 30x
  genome"). The tool pages themselves are thin shells; only their
  `data-page-id` (for notes) and `data-tool` differ.
- **Genome viewer** (`viewer.html`) runs igv.js 3.8.10 (vendored in
  `shared/vendor/igv/`, MIT) on about 1.4 MB of simulated reads and calls in
  `shared/data/igv/`: short windows of real GRCh38 around the genes and
  markers the other pages mention, with planted variants for the family.
  `python3 gui/mockups/build_igv_demo.py --ref path/to/hs38.fa.gz` rebuilds
  them byte for byte. The page makes no requests off its own origin, and it
  needs a server (not `file://`) to load the data.
  The catalog also covers file conversion and repair, sample overrides,
  checksum manifests, batch preparation, specialist VCF annotations,
  chromosome sets, Nanopore basecalling and adaptive-sampling panels, and
  dog/cat alignment. Related operations share a page; job links return to
  that page. Folder and signal inputs are paths on the connected computer,
  not browser uploads. Research ACMG classification and optional public
  Dorado model downloads require explicit acknowledgement.
  File-housekeeping estimates are illustrative, scaled to file size and CPU
  threads, not benchmark claims.
- **Current-main review (2026-11-20):** `vcf call` combines the selected variant
  types; DeepVariant shows its native haploid/PAR policy and Clair3 has an
  explicit GPU/MPS opt-in. Public-data downloads default off. Research ACMG
  defaults to installed library data; per-run site lookups disclose variant
  positions sent to Google Cloud Storage and Ensembl. Windows x86-64 fastVEP
  and the desktop remote connection are available; non-loopback HTTP server
  listening is **Coming in the next release** while its change is in the queue.
  Settings separates the movable `usersWorkspace` from the hidden app-managed
  `bundleWorkspace`; results default to `wgse/` beside lab inputs and scratch
  work stays separate. The viewer has tiny simulated panel and coverage tracks,
  illustrative chromosome bands (not real cytoband measurements), and missing
  reference, index, gene-map, cytoband and 16-track-limit review states.
  `?lang=de`, `?lang=fr` and `?lang=pt-BR` localize these viewer error messages.
- **2026-12-02 refresh:** the v2 catalog includes diploid consensus FASTA,
  VCF merge, gene callability and panel audit. Try the
  [multi-sample VCF example](versions/v2/tool-variant-table.html?demo=multi-vcf)
  or [missing runtime recovery](versions/v2/tool-file-info.html?demo=nocli).
  Downloads are simulated and require approval; preview update checks start
  off. Jobs distinguish active work from history and hide logs independently
  from stopping a job.
  It uses the same pinned igv viewport-lifecycle repair as the desktop.
  The added `panel.bed` and `coverage.bedgraph` contain only hand-written
  simulated intervals and depths; their `.gz`/`.tbi` pairs were built with
  `bgzip -c` and `tabix -p bed`. `coverage.bw` (767 bytes) contains those same
  coverage rows, written with pyBigWig and the GRCh38 chr19/chrM lengths.
  `node gui/mockups/build_coverage_demo.mjs` embeds the plain coverage and
  bigWig fixtures in a static JavaScript data file (`--check` verifies it).
  The Pages publisher on main does not allow `.bedgraph` or `.bw`; the
  preview creates native browser Files from those embedded bytes, as in manual
  local-file viewing. Indexed `.bedgraph.gz`/`.tbi` tracks use same-origin
  Range reads. No publishing allowlist or security setting is changed.
- **Demo state** (`shared/shells/v2/state.js`): rename or remove a person,
  say whose the unassigned reads are, pick files and options, fix Alex's
  BAM or download bwa-mem2's index. Pages mark what changes with
  `data-v2-*` attributes listed at the top of that file. **Settings →
  Mockup → Reset the demo** puts everything back.
- **Mockup settings**: the computer chip in the top bar (“This Mac”) is a
  review control. It pretends WGS Extract runs on a MacBook Pro or Air, a
  Linux workstation with an NVIDIA GPU, a Linux ARM64 server, or a Windows PC
  or laptop (`shared/shells/v2/machine.js`). Disks, paths, aligners, GPUs and
  which tools are available follow `docs/windows.md` and `docs/linux-arm64.md`.
  **Custom** builds your own computer (`machine-editor.js`): OS, ARM64 or
  x86-64 (an Intel Mac loses Metal, the native Apple-silicon builds and
  Clair3), processor, cores, memory, GPU and its memory, up to six extra
  volumes, and which optional tool sets are installed.
  `shared/shells/v2/machine-spec.js` checks it, in the browser and on the
  shared server alike. On a shared server the choice is the server's, so
  every browser connected to it follows it.
- **Generated files** (`shared/shells/v2/api-files.js`, `generated.js`): Add
  files › **Add generated files** adds made-up files (whole genomes from
  several companies, long reads, exomes, FASTQ, VCFs, DNA-test kits) from a
  catalog, for made-up people, a new named person, someone in the library or
  nobody. They take disk space, show in the library and on
  `person-added.html?id=`, and every tool can run on them. Mockup settings ›
  **Generated files catalog** edits the templates. See MOCK_API.md.
- **Region picker** (`shared/shells/v2/region.js`): every tool that takes
  `--region` gets the same control: the whole genome, chromosomes or part of
  one, a gene, or the exact text. Chromosome names follow the file's build
  (`chr1` on GRCh38, `1` on GRCh37).
- **Learn** (`learn.html`, `learn-*.html`): eight ordered introductory lessons
  and a searchable A–Z glossary. Definitions and acronym expansions come from
  `shared/shells/v2/glossary-data.js`; each stable key has a `#term-<key>`
  glossary anchor. Set an entry's `learn` to a lesson section; external `link`
  references are secondary. Tool definitions can add `lesson: {href, label}`
  to connect their “What is this for?” explainer to a lesson. Register new
  lesson pages in both lists in `shared/versions.js` so the index, version
  switch and Compare can find them.

## Review and leave notes

Every page has a dark bar on top that is not part of the design:

| Control | Does |
| --- | --- |
| ← Mockups | back to the index |
| A / B / C | which direction the page belongs to |
| Fit · Phone · Tablet · Desktop | shows the page at 390×844, 820×1180, 1440×900, or the window size |
| ☾ / ☀ | light or dark theme |
| Annotate (count) | annotate mode, with the number of open notes; key **A** |
| Notes | the list of notes on the page; key **N** |

The app’s own **Basic / Advanced** switch is at the bottom of the sidebar (or in
Settings on a phone). Most buttons do something small: open a dialog, show a
toast, switch a view. Choices you make are remembered across pages.

In v2, file/folder choosers open the generated-file catalog or simulated volume
picker; they never access real files. Mockup settings also has **Apply review
scenario** for an empty library, no jobs, or full disks. Jobs offer logs and
retry/resume after failure or cancellation, and unsafe removals link to the
jobs that must be cancelled first. See [MOCK_API.md](MOCK_API.md) for routes
and recovery behavior.

Run the mock server's focused edge-case tests (no packages or server needed):

```sh
node --test gui/mockups/mock-server/edge.test.mjs
```

In annotate mode, click any element, or drag a box over an area, and write a
note. Pick who you are once (theontho, Randy or another name); the browser
remembers it. From the keyboard: Tab to an element and press Enter. Pins show
where each note is and follow their element when the window or viewport
changes; a note on something hidden in the current view says so in the list.

In the Notes panel you can reply, resolve or reopen, filter open/resolved/all,
jump to a note’s element, add a whole-page note, and Export/Import JSON.

## How notes travel through git

With `serve.py` running, notes are written to
`gui/mockups/feedback/<page-id>.json`, one file per page, as they are made.
Commit them like any other change:

```sh
git add gui/mockups/feedback && git commit -m "Mockup notes" && git push
```

The other person pulls, runs `just mockups`, and sees the notes pinned in place,
replies to them, and commits again. The files are pretty-printed with sorted
keys, and notes are keyed by random ids, so two people adding notes to the same
page usually merge without conflict. If git does report a conflict in a
feedback file, keep both sides’ notes, then run
`python3 gui/mockups/serve.py --check`, which validates and tidies every
feedback file.

Without the server (the published site, or a page opened from disk), notes
live in the browser’s local storage, and a yellow banner in the Notes panel
says so. The published site also shows the notes committed in `feedback/`
(the Pages workflow lists them in `feedback/_pages.json`). Use **Export
JSON** and save the file as `gui/mockups/feedback/<page-id>.json`; **Import
JSON** merges a committed file into the browser so you can see others’ notes.
Browser documents are keyed by both idea and page, so main and Pages previews
cannot mix their reviews. Existing browser documents migrate once without
deleting notes: explicit idea identities are preserved; older unstamped
documents belong to main. Committed preview files without an idea are stamped
with that preview when exported. Static imports preserve each document's idea.

### Handing notes to an AI agent

Every feedback file starts with an `"about"` field: a fixed paragraph that
tells any AI agent what the file is (review notes on these mockups, in this
repository and branch), what the fields mean, and how to act on them (read
this README and DESIGN.md, change the mockups for each open note, keep the
design system consistent, reply in the thread and mark it resolved). It is
written by `serve.py` and by **Export JSON**, and it is the same in every
file, so it never shows up in diffs; exports from a branch preview name that
branch instead of `main`. Import ignores it.

So Randy (or anyone) can annotate on the published site, press **Export
JSON**, and give the downloaded file to their agent with “apply these notes”;
the file explains itself. The text lives in `shared/annotate/about.js`.

A note looks like this:

```json
{
  "anchor": {"annot": "start", "label": "button “Convert”", "path": "", "x": 0.42, "y": 0.5},
  "author": "Randy",
  "context": {"depth": "basic", "theme": "dark", "viewport": "phone"},
  "created": "2026-11-11T17:02:11Z",
  "id": "n3fa9c1d2e4",
  "replies": [{"author": "theontho", "created": "…", "id": "r…", "text": "Agreed"}],
  "status": "open",
  "text": "Should this say Start?",
  "updated": "2026-11-11T17:05:40Z"
}
```

`anchor.annot` is the nearest `data-annot-id` on the page, `path` a CSS path
below it, and `x`/`y` (and `w`/`h` for a box) fractions of that element. Notes
by “AI” are questions from the designer about decisions to make.

## The iteration loop

1. **Annotate** on the published site or locally (`just mockups`).
2. **Save the notes to the repo:** locally they are already in
   `gui/mockups/feedback/`; from the published site, Export JSON and commit it
   there (or hand it straight to an agent, above).
3. **Change the mockups on a `mockups/<name>` branch** of this repository
   (an agent or a person), replying in each note’s thread, and push it.
4. **Review the preview** at
   `https://wgsextract.github.io/wgsextract-cli/app/mockups/preview/<name>/`,
   up a few minutes after each push. `<name>` is the branch name after
   `mockups/`, lower-cased, with anything but letters, digits and `-` turned
   into `-` (`mockups/Randy-nav` → `randy-nav`). All previews are listed at
   <https://wgsextract.github.io/wgsextract-cli/app/mockups/preview/>. A yellow
   banner says which branch and commit you’re looking at. Notes there stay in
   your browser; Export them and commit them to the same branch.
5. **Open a PR from the branch to `main` and merge it.** That publishes the
   change at <https://wgsextract.github.io/wgsextract-cli/app/mockups/>.
   Deleting the branch removes its preview.

How it’s built: pushing or deleting a `mockups/*` branch runs
`.github/workflows/mockup_previews.yml`, which only starts the Pages workflow
(`pages.yml`) on `main`; the `github-pages` environment deploys from `main`
alone. That workflow runs `scripts/build_mockup_previews.py` from `main`,
which copies just the static files (HTML, CSS, JS, JSON, images, Markdown,
and small demo genome files such as BAM, CRAM, FASTA and their indexes)
under `gui/mockups/` of each branch, read from `git archive` and never run.
Only branches of this repository count, so only people with write access can
publish a preview; forks can’t. Pages also republishes on every push to
`main` that touches `gui/mockups/**`. If something didn’t update, start it by
hand: `gh workflow run pages.yml --ref main`.

Which iteration is this? The footer of each mockups index names the branch
(or `main`), commit and date it was published from; a checkout says “Local
copy”. The Pages build writes that into `shared/version.js` in the published
copies only.

## Hosted review server

Run the shared review space on a review host you control, reachable over a
private network. It is separate from GitHub Pages. Replace `<review-host>`
with the private DNS name or address used by reviewers:

- Main: `http://<review-host>:8765/`
- All notes: `http://<review-host>:8765/notes.html`
- Ideas: `/preview/`, with `mockups/<name>` at `/preview/<name>/`.

All configured addresses for one server use the same database. Notes, replies
and resolutions save immediately; refresh another browser or reopen its Notes
panel to see changes. Hosted pages never store notes in browser localStorage,
including during an API outage or an update restart. A marker injected into each HTML
page and `version.js` selects server-only storage, independently of the hostname.
If the API is unavailable, the page says “Review server unavailable, retrying;
notes can't be saved yet”, blocks saves and keeps the editor draft open.
Retries back off from half a second to fifteen seconds. Browser storage is
only for preferences (name, theme, viewport); Pages and `file://` retain their
browser-local notes workflow.

All notes has idea, page, author and status filters, in-place note
links, Export all, and Import. Imports merge by note id and newer `updated`
timestamps: importing the same export twice does not duplicate notes or replies.
Exports include the self-describing `about` text and a `pages` array, each
with its `idea` (`main`, the full `mockups/*` branch name, or `local/<branch>`), `page`, `title`,
`notes` and server-relative `url`. The full branch name is the stable identity:
colliding URL slugs may change order after pushes, but notes never change ideas. Existing
committed notes were imported once into `main`. Notes on deleted preview
branches remain in the database/export even though their pages are no longer
available. All notes marks these entries “(idea removed)” without a link;
their API/export documents omit `url`. Author names are self-selected, not authenticated.

The server accepts socket peers only from loopback, RFC1918, tailnet
`100.64.0.0/10`, IPv6 loopback and ULA. Forwarding headers are ignored.
POSTs with an Origin must match the request's explicitly allowed host and port.
Do not forward this port to the Internet; there are no accounts or TLS.
`file://` and GitHub Pages still use browser-local notes, not this database.

### Run the shared store locally

```sh
python3 gui/mockups/serve.py --db out/mockups/notes.db
# Optional read-only static snapshots from a bare clone:
git clone --bare https://github.com/WGSExtract/wgsextract-cli out/mockups/repo.git
python3 gui/mockups/serve.py --db out/mockups/notes.db --repo out/mockups/repo.git
```

`--refresh-minutes 5` is the default. The fetch worker reads `main` and
`mockups/*` from the bare clone's `origin`; snapshot files are extracted
with the Pages publisher's exact branch naming and static allow-list, never
executed. Cache directories are keyed by commit and idea; the previous
snapshot is retained briefly for in-flight requests. Shared review tooling
and the text-only DOM helpers in `shared/core.js` are served from the running
app so older ideas also get the shared API and safe note rendering.
Review text is never interpreted as HTML; the DOM helper has no HTML escape hatch.
Hosted refresh includes every idea; the twenty-preview limit applies only to
the Pages publisher. Cache pruning removes only snapshots carrying this
server's ownership marker, never unrelated output folders or repositories.
Startup never waits for GitHub: it restores the last published cache mapping
(or scans completed snapshots if necessary) and refreshes in the background.
During an outage it retries every 15 seconds, or sooner if the configured
refresh interval is shorter. Even with an empty cache, the notes API and
All notes view stay available; uncached mockup pages return 404 until fetched.
Without `--db`, the original per-page `feedback/*.json` workflow is unchanged.
For additional listening authorities use repeatable `--allow-host HOST:PORT`.

### Review a local branch without pushing to GitHub

The direct-push repository is separate from the GitHub mirror. You need SSH
access as the review account on the host; an HTTP connection alone cannot publish
branches. In your working checkout, once:

```sh
git remote add review '<review-user>@<review-host>:mockup-server/local.git'
```

Commit your in-progress mockup edits locally, then push the current branch:

```sh
git push review HEAD:my-idea
```

Open `http://<review-host>:8765/local/my-idea/`.
The page is labelled **“Local push, not on GitHub”**, with its commit.
Branch names use the Pages publisher's slug rules. This push does not publish
anything to GitHub and does not change `main`; GitHub previews still live under
`/preview/`, so the namespaces cannot collide. Notes use the stable identity
`local/my-idea`, in the same notes database as every other idea.
Shallow development clones are supported; there is no need to download the
repository's complete history before pushing a review.

The trusted `post-receive` hook only touches `refresh.trigger`. A lightweight
worker watches it every second and archives only allowed static files; no
pushed programs or hooks are run. Local refreshes are independent of GitHub
fetches, even if GitHub is down. To update the same idea, push again (use
`--force-with-lease` if you rewrote your local history).

Delete the preview when finished:

```sh
git push review :my-idea
```

Its notes remain in All notes/export until explicitly deleted. The GitHub
fetch never prunes or modifies this separate push repository.
**Refresh ideas** in the top review bar requests an immediate refresh of both
sources. The equivalent endpoint is `POST /api/refresh` with JSON `{}`,
subject to the usual private-client and same-origin checks.

For a local test server, initialize a separate push target with
`python3 gui/mockups/hosting/local_repo.py --root out/mockups`,
then add `--local-repo out/mockups/local.git` to the server command above.

### Export back to git

Run on the host (or copy a backup to a local `out/` folder first):

```sh
python3 gui/mockups/serve.py --db "$HOME/mockup-server/notes.db" \
  --export-feedback "$HOME/mockup-server/export"
```

`export/<page>.json` belongs in main's `gui/mockups/feedback/`.
`export/preview/<slug>-<branch-hash>/<page>.json` belongs in the branch named
by the document's `idea`, in its
`gui/mockups/feedback/`. Copy only the relevant idea, review the diff, commit
and push; never commit the live DB. **Export all** is a portable JSON download,
not per-page files. `--import-feedback DIR` imports only `DIR/*.json` into
main and exits; do not schedule it (it could resurrect deliberately deleted
notes). `/api/import` accepts an all-notes export, `/api/export` returns it,
and `/api/notes` lists flattened notes with optional `idea`, `page`, `status`
and `author` query filters. Per-page `/api/feedback/<page>?idea=mockups%2F<branch>`
retains the add/reply/status/edit/delete/merge operations.
Bulk JSON imports accept up to 32 MiB (ordinary note changes stay limited to
512 KiB). Larger archives can be split into `pages` batches or imported from
per-page files with the CLI.

### Reproduce the unattended setup

On a macOS review host you control, run as the review account, substituting
the private hostname. The deployment defaults to `~/mockup-server` in that
account's launchd `user` domain. Python 3.9+ and git must already exist.

```sh
mkdir -p "$HOME/mockup-server"
cd "$HOME/mockup-server"
git clone --bare https://github.com/WGSExtract/wgsextract-cli repo.git
git clone --branch main https://github.com/WGSExtract/wgsextract-cli app
/usr/bin/python3 app/gui/mockups/serve.py --db notes.db \
  --import-feedback app/gui/mockups/feedback
/usr/bin/python3 app/gui/mockups/hosting/install.py --allow-host '<review-host>:8765'
```

Repeat `--allow-host HOST:PORT` for each additional private address reviewers use.

Before the implementation PR merges, clone branch `feat/776-mockup-server`
instead of main. The update job fetches every five minutes and fast-forwards
the app checkout, refusing local edits. Once its HEAD is contained in main
(or GitHub reports its PR merged, including squash merges), it switches
to main. It restarts the server whenever the app commit changes.
The last successfully requested restart is recorded in `app-restarted.sha`;
a failed launchd restart is retried even when the checkout has not advanced again.
For a manual switch after merge:

```sh
git -C "$HOME/mockup-server/app" fetch origin main
git -C "$HOME/mockup-server/app" checkout main ||
  git -C "$HOME/mockup-server/app" checkout -b main FETCH_HEAD
git -C "$HOME/mockup-server/app" merge --ff-only FETCH_HEAD
launchctl kickstart -k "user/$(id -u)/org.wgsextract.mockups"
```

`hosting/server.plist.template` and `hosting/install.py` install three jobs
in `~/Library/LaunchAgents`, bootstrapped into `user/<uid>`, not `gui/<uid>`:

- `org.wgsextract.mockups`: RunAtLoad + KeepAlive, port 8765, low-priority I/O.
- `org.wgsextract.mockups.backup`: 03:15 local time nightly; SQLite's online
  backup API, integrity checked, atomically replaced, newest 14 dated DBs kept.
- `org.wgsextract.mockups.update`: five-minute app refresh/restart.

Logs are in `logs/`, snapshots in `cache/`, backups in `backups/notes-YYYYMMDD.db`.
The installer also initializes `local.git` and its refresh-only post-receive
hook. Re-run it when upgrading an existing deployment to enable direct pushes.
Run `python3 app/gui/mockups/hosting/backup.py` for an immediate backup.
For restore, boot out the server first, preserve the current DB and its
`-wal`/`-shm` files, copy the chosen backup to `notes.db`, and bootstrap again.
Check with `launchctl print "user/$(id -u)/org.wgsextract.mockups"` and
`curl http://127.0.0.1:8765/api/health`.

On a Linux machine that can reach the review host, install the watchdog as the
current user. Substitute `@HOST@` with a noninteractive SSH destination and
`@HEALTH_URL@` with the full private health URL:

```sh
mkdir -p ~/.local/lib/mockup-server ~/.config/systemd/user
install -m 755 gui/mockups/hosting/watchdog.sh ~/.local/lib/mockup-server/watchdog.sh
sed -e 's|@HOST@|<review-user>@<review-host>|g' \
    -e 's|@HEALTH_URL@|http://<review-host>:8765/api/health|g' \
    gui/mockups/hosting/mockup-server-watchdog.service \
    > ~/.config/systemd/user/mockup-server-watchdog.service
cp gui/mockups/hosting/mockup-server-watchdog.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now mockup-server-watchdog.timer
systemctl --user start mockup-server-watchdog.service
```

The watchdog requires both `--host` and `--url`. Its SSH destination must
use the installer's default root and launchd domain for automatic recovery.
It also requires curl and agent-coord at `~/.local/bin/agent-coord`
(systemd's default PATH omits that folder).
Every five minutes it probes the configured `/api/health` URL.
On failure it runs `hosting/recover.py`, which restores all three launchd
registrations and kickstarts an existing server without forcing the nightly
backup to run. It then checks health again and exits nonzero if the server
is still down, even when it has already alerted on that outage.
The watchdog alerts through agent-coord on the first outage, a change in the
failure reason or a recovery, including a successful restart. It sends a
reminder every four hours while the same outage continues;
`--reminder-interval` overrides that interval in seconds.
The watchdog remembers the last status in
`${XDG_STATE_HOME:-$HOME/.local/state}/mockup-server/watchdog.state`;
use `--state-file` to give a different host or drill its own state.
For testing reminders, `--now` overrides the clock with Unix seconds.
Checks sharing a state file do not overlap. With util-linux `flock`, the OS releases the
lock when the check exits. On hosts without `flock`, if forced termination
leaves a sibling `.lockdir` directory, remove it only after confirming no
check is running.
For a safe unreachable-host drill:

```sh
~/.local/lib/mockup-server/watchdog.sh --host mockup-watchdog-unreachable.invalid \
  --url http://127.0.0.1:1/api/health --retry-delay 0 \
  --state-file ~/.local/state/mockup-server/watchdog-drill.state
```

This reports failure without contacting the real review host.
The timer needs the watchdog machine online; KeepAlive handles ordinary
server crashes without it. Inspect the watchdog log with
`journalctl --user -u mockup-server-watchdog.service`.

## Folder layout

```
gui/mockups/
  index.html            gallery of directions and screens, overall notes
  DESIGN.md README.md
  serve.py              static server + notes API (stdlib only)
  feedback/             <page-id>.json notes, committed
  design-system/
    wgse.css            link this: imports tokens, base and components
    tokens.css base.css components/*.css
    design-system.html  every token and component, light and dark
  icons/
    lucide/*.svg        Lucide UI icons (ISC, see lucide/LICENSE)
    logos/*.svg         three app logomark options
    build_icons.py      bundles the SVGs into icons.js (run after edits)
    icons.js icons.html
  directions/
    a/                  Guided: home, microarray wizard
    b/                  Console: dashboard, microarray batch form
    c/                  Genome hub (recommended): every screen
  versions/
    v2/                 People first: every screen, v2.css + css/*.css
  compare.html          one screen in two versions, side by side
  shared/
    versions.js         the versions and which file is each screen
    boot.js             loads the runtime below in order
    core.js theme.js icons.js ui.js palette.js chrome.js start.js
    version.js          “local”; the Pages build stamps the commit here
    data/               illustrative genomes, jobs, catalogs
      igv/              the genome viewer's demo CRAM, BAM, VCF and FASTA
    vendor/igv/         igv.js, its licence and version
    render/             data-driven blocks (tables, jobs, charts, shell)
    shells/             each direction’s navigation; shells/v2/ holds v2's
                        state, machine profiles, region picker and tool engine
    annotate/           the notes tool (store, anchors, pins, panel, about.js)
    mockup.css docs.css
  thumbs/               small screenshots for the index
```

No build step, no external fonts or CDNs: plain CSS and classic scripts, so the
pages also work offline and from `file://`.

## Add or change a mockup

1. Copy a page in the same direction, say `directions/c/convert.html`, and
   change `data-page-id` (unique, `<direction>-<name>`), `data-title` and
   `data-nav` on `<body>`. Keep the two stylesheet links and `boot.js`.
2. Write the content inside `<div class="page">` with the design-system
   classes; see `design-system/design-system.html`. Icons are
   `<i data-icon="name"></i>` with names from `icons/icons.html`.
3. Put a `data-annot-id` on each meaningful part (sections, cards, key
   buttons) so notes stay attached when the markup changes. Don’t rename ids
   that have notes.
4. Reuse data blocks instead of copying markup, e.g.
   `<div data-render="library-table">`, `data-render="jobs"`,
   `data-render="destinations"` (see `shared/render/`).
5. Interactions are attributes, not page scripts: `data-open="#dialog"`,
   `data-toast="…"`, `data-seg` with `data-when`, tabs with `role="tab"`
   (see the top of `shared/ui.js`).
6. Link it from `index.html`. Root ruff/pytest and the app’s lint skip this
   folder; check pages in a browser at phone and desktop sizes.

Sample data is illustrative: v1 names follow the GIAB HG002 trio and v2 uses
made-up people (the McDonald family and Alex Moreno); sizes, coverage and
haplogroups are realistic-looking, not measured.
