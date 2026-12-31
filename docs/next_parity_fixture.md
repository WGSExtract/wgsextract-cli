# Next desktop parity fixture

Use this disposable workspace to compare the Next desktop UI with the v2
mockups. It has no real genomes, downloaded references, or sample-derived
results. The fixture generator does not contact the network, start the app,
install tools, or change an existing workspace. It refuses to overwrite a
destination. Create a fresh fixture if you want to undo changes made during a
review.

## Prepare the fixture on Linux

**The desktop-host procedure is not yet qualified for the Go daemon.** The
former Node entry point, `gui/app/dist/web/src/server/main.js`, is no longer
built. There is no verified replacement launch recipe for this fixture here;
the viewer and coverage commands below remain pending that qualification.

Preparation requires the CLI's locked default Pixi environment, including
`samtools`, `bgzip` and `bcftools`, already provisioned. From the repository root:

```sh
pixi run --locked --no-install python scripts/next_parity_fixture.py out/next-review
```

This creates the fixture without starting the desktop host.

## Current desktop launcher and remaining qualification

The supported development entry point is `make -C gui run` (see
[GUI development](../gui/README.md#getting-started)). It builds the Web UI and
uses `node gui/app/scripts/run-daemon.mjs` to launch the local Go daemon,
`wgsextractd`, rather than a Node server. The launcher accepts the daemon's
`--bundle`, `--host`, `--port` and `--ui` flags; there is no `--locale` flag.
**The normal development command is not an isolated fixture launch.**

Prerequisites for that host and the checks below are:

- Node.js and the locked GUI npm dependencies described in
  [developer setup](../gui/devdocs/developer_setup.md), with Classic and Next
  assets built by `npm --prefix gui/app run build` and
  `npm --prefix gui/app run build:next` when calling the launcher directly.
- A compatible existing `wgsextractd`, supplied with `WGSEXTRACTD_BIN`, or the
  Go version declared in `daemon/go.mod` and its build dependencies. Without
  the override, the launcher may compile or rebuild the daemon; starting it
  is not necessarily a build-free operation.
- An existing CLI Python runtime and the native tools needed by the fixture
  and coverage jobs. Building the Web UI or daemon does not provision those
  tools. The daemon accepts `--python` to select the worker interpreter.
- The existing Playwright browser used by the viewer and coverage checks
  (Chromium by default, or WebKit for `--browser webkit`).

A daemon-based fixture launch still needs to verify these details:

1. Keep `HOME` at the fixture's `home` directory and `XDG_DATA_HOME`,
   `XDG_CONFIG_HOME`, `XDG_CACHE_HOME` and `TMPDIR` in separate directories
   inside the fixture. On Linux, the launcher derives its default app-support
   folder from `XDG_DATA_HOME`; a fresh development container derives the
   default users workspace as `$HOME/wgs-extract-dev`. These source defaults
   support isolation, but have not been exercised end-to-end with this
   fixture under the daemon. Any explicit storage paths must also point
   inside the fixture.
2. Generate a fresh fixture with the current script. It writes saved jobs and
   the Library registry under `home/wgs-extract-dev/server/`, matching the Go
   daemon's workspace storage defaults. Its `state_directory` setting points
   to the same disposable workspace so the CLI also uses that `server/`
   directory. Older fixtures with `state/server/` are not migrated by the
   generator; use a new destination. A focused native-daemon regression verifies
   all seven saved job IDs and statuses, Reginald's CRAM, and the seeded family
   relationships through the loopback API, with explicit isolated workspace
   and config paths and networking off. This does not qualify the desktop
   launcher, Setup, viewer or coverage jobs; verify those separately.
3. Verify Setup with **Stay offline**, the viewer check, and the complete
   `installed-coverage.mjs` run against the isolated host before calling this
   procedure qualified. The focused Vite/mock tooltip checks do not test
   daemon startup or scientific jobs.

The generator's `--installed` option selects `home/wgs-extract` instead of
`home/wgs-extract-dev`. The corresponding `WGSExtract-gui` app-data container
also needs separate qualification; do not treat the development and installed
storage layouts as interchangeable.

## What to compare

| Screen | Fixture |
|---|---|
| Library and people | Reginald’s indexed CRAM; Gordon’s GRCh37 BAM and an indexed CRAM; Helen’s indexed DeepVariant-shaped VCF; Alex’s GRCh38 BAM without an index and a 23andMe-shaped kit; two unassigned FASTQ mates |
| Add files | Open `mygenomes` in the allowed-folder picker. Select Alex’s BAM and both FASTQ mates, choose **Review files**, and assign or skip each file. Do this after baseline screenshots if you intend to save changes. |
| Jobs | A failed index job, a finished DNA-test export, and a realign checkpoint at 47%. The checkpoint displays as Interrupted and offers **Resume offline**, but the fixture does not supply a step journal or start a workload. |
| Result | Open the saved `parity-export` job from Jobs. Its plain-text CombinedKit and MyHeritage-format artifact are synthetic; do not upload them. **Make files for another site** rechecks the local input and prefills it without starting a job. |
| Ancestry and lineage | Open Reginald’s CRAM or Alex’s kit. Saved synthetic metrics and artifact fingerprints exercise the installed result lookup without running scientific analysis. The illustrative labels and percentages are not inferred from the reads. |
| Reference data and viewer | The one installed FASTA is a tiny `parity-hs38.fa.gz`, with indexes and a dictionary. Open the CRAM viewer from Reginald’s source row. The viewer can verify that the CRAM matches this FASTA. |

Real samtools, bgzip, and bcftools generate and index the tiny files. The BAM
headers carry GRCh37 or GRCh38 primary-contig lengths for the CLI’s build
detection, not full reference dictionaries. The CRAMs use the actual tiny
FASTA so their reference checks are honest. Accordingly, the fixture cannot
establish that those files use the exact catalog aliases `hs38`, `hs37d5`, or
`hs38d1`, and the CLI must not report them as verified against those references.
Do not install or substitute a catalog genome merely to make the review labels
match. The toolchains, free space, and timing estimates shown by the app are
the current host’s values, not the illustrative values from the mockups.

## Check that reads render

After verifying isolated daemon startup and storage as described above, run the
Chromium check from the repository root with `samtools` on `PATH`. The command
assumes the fixture is served on loopback port 8803:

```sh
node gui/app/scripts/verify-viewer-parity.mjs --url http://127.0.0.1:8803 \
  --fixture out/next-review --out out/next-review/viewer-proof
```

The check opens Reginald’s scoped CRAM and clicks its read at `chr1:101–200`.
It checks the person and filename on the track, locus navigation, toggling the
scoped track, and recovery from Alex’s missing BAM index. It also decodes the
CRAM to a BAM with the same reference dictionary and opens it with New UI's
manual local-file picker. It checks the filename labels on the BAM and a
synthetic BED overlay, then follows the link to the Learn read pileup.
Pass `--browser webkit` to repeat the proof in WebKit. If that environment
does not have samtools, pass `--bam` with the BAM from the first run; its
index must be beside it. The screenshots and browser console/byte-response
log stay in the requested output directory.

## Check saved coverage

Run this only against the disposable fixture host after verifying isolated
daemon startup and storage. The check runs regional sampled coverage and whole-file detailed
coverage with depth bands, then checks the saved job pages, Reginald’s chart and
table, and the Library depth. Pass `--browser webkit` to repeat with WebKit.

```sh
node gui/next/tests/installed-coverage.mjs --url http://127.0.0.1:8803 \
  --ref out/next-review/home/wgs-extract-dev/references/genomes/parity-hs38.fa.gz \
  --out out/next-review/coverage-proof
```
