# Next desktop parity fixture

Use this disposable workspace to compare the Next desktop UI with the v2
mockups. It has no real genomes, downloaded references, or sample-derived
results. The fixture generator does not contact the network, start the app,
install tools, or change an existing workspace. It refuses to overwrite a
destination. Create a fresh fixture if you want to undo changes made during a
review.

## Run the desktop host on Linux

From the repository root, with the CLI's default Pixi environment and GUI
development dependencies already provisioned:

```sh
npm --prefix gui/app run build
npm --prefix gui/app run build:next
pixi run --no-install --frozen python scripts/next_parity_fixture.py out/next-review

fixture="$PWD/out/next-review"
mkdir -p "$fixture/data" "$fixture/config" "$fixture/cache" "$fixture/tmp"
HOME="$fixture/home" \
XDG_DATA_HOME="$fixture/data" \
XDG_CONFIG_HOME="$fixture/config" \
XDG_CACHE_HOME="$fixture/cache" \
TMPDIR="$fixture/tmp" \
WGSEXTRACT_APP_DIR="$PWD" \
node gui/app/dist/web/src/server/main.js \
  --bundle gui/examples/WGSExtract --host 127.0.0.1 --port 8803 --ui next --locale en
```

Open `http://127.0.0.1:8803/next/` in Chromium and choose **Stay offline**
in Setup. This runs the production Next build through the desktop's real Node
host and CLI bridge, not the Vite preview. `HOME` and the XDG directories
keep both the users workspace and app support data separate from your regular
installation. Stop this process with Ctrl-C when finished.

If running the same host with the installed app-data container instead of the
development container, pass `--installed` to the fixture generator and
`WGSEXTRACT_GUI_APP_DATA_NAME=WGSExtract-gui` to the host. Keep the same
isolated `HOME` and XDG directories.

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

With the development host running on this fixture, run the Chromium check
from the repository root with `samtools` on `PATH`:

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

Run this only against the disposable fixture host. The check runs regional sampled
coverage and whole-file detailed coverage with depth bands, then checks the saved
job pages, Reginald’s chart and table, and the Library depth. Pass `--browser webkit`
to repeat with WebKit.

```sh
node gui/next/tests/installed-coverage.mjs --url http://127.0.0.1:8803 \
  --ref out/next-review/home/wgs-extract-dev/references/genomes/parity-hs38.fa.gz \
  --out out/next-review/coverage-proof
```
