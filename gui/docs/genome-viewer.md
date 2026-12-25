# Built-in genome viewer

Open **Genome viewer** in the WGS Extract sidebar to inspect local reads and
variants with the bundled igv.js. There is no separate IGV installation, upload,
online reference lookup or CDN connection. Local viewing stays offline.
Remote viewing requires the explicit connection and transfer consent below.

In Next, choose **View** beside a BAM, CRAM or compressed VCF on a person’s
page or a saved job result. The **Genome viewer** sidebar page also lists
Library tracks. The viewer shows the selected file and matching installed
reference in the current window. Its Back button restores the page and control
you opened it from. If a file moved, an index is missing, or no reference
matches, follow the repair option and try again. A contextual launch does not
offer remote viewing or send the file anywhere.

Use **Choose files manually** on the Next viewer page for the file picker and
additional panels and coverage, or expand **View files on a remote server**
directly on the **Genome viewer** page for the separate remote-view workflow.

## Open a local file

After choosing an indexed BAM/CRAM or bgzip VCF/gVCF on a tool page, choose
**IGV Viewer** in the **Information** section of **BAM / CRAM: Analyze & Report** (or **VCF / gVCF: Analyze & Report**). You can also open **Genome viewer**, enter the full path under
**Local file path**, and choose **Open library file**.
Files do not need to be inside the **My Genomes** folder; any indexed local
BAM/CRAM/VCF (and matching index) on this computer can be opened directly.

The viewer reads the header with the installed CLI's samtools or bcftools.
It uses the CLI's local reference-library resolver and verifies the sequence
names and lengths against the installed FASTA index. For headers with sequence
checksums, including CRAM, the installed `.dict` must also match those checksums.
It does not scan the whole reference to create a dictionary. The reference
library and its separately configured genome folder are both supported.
If the exact reference or indexes are missing, install them in
**Reference Genomes** using its explicit download flow, then try again.
No CRAM reference URL is followed and nothing is downloaded automatically.

Enter an optional **1-based, inclusive** position such as
`chr20:1000-2000`; leaving it empty automatically zooms to a 100 bp well-mapped
region on the first chromosome, avoiding telomeres, centromeres and low-mapped
regions, and showing reference bases, read segments and any visible variants.
When indexed build-matching annotation data is installed in the configured
reference library (such as RefSeq gene spans, cytobands, microarray rsIDs
`All_SNPs_<build>_ref.tab.gz`, dbSNP, ClinVar, PharmGKB, gnomAD, PhyloP or
GERP), the viewer loads those tracks automatically over the same local grant.
The loaded reference's filename appears beside the status. The existing
browser-file workflow below is available for files outside the configured
libraries.

### Add panels, regions or coverage

In **Optional panels and coverage**, enter one full file path per line, then
choose **Open library file**. You can add up to 16 local tracks alongside the
BAM/CRAM/VCF that selects the reference. To remove a track, delete its path and
reopen.

- Use plain `.bed` for panels/regions and `.bedgraph` for coverage or methylation
  values. Plain text tracks have a 32 MiB limit and load in full.
- For larger BED/bedGraph tracks, use BGZF `.bed.gz` or `.bedgraph.gz` with an
  adjacent `.tbi` or `.csi` index. Sort by chromosome and start, compress with
  `bgzip`, then run `tabix -p bed file.bed.gz` (add `-C` for CSI).
  Use the BED preset for bedGraph too: both use zero-based, half-open intervals.
  Ordinary gzip, `.bgz` and other compression suffixes are unsupported for these
  supplemental tracks. Prepare them before opening; the viewer does not install
  tools or create indexes.
- Use `.bw` or `.bigwig` for range-indexed coverage/methylation. Do not compress
  bigWig with gzip or add a tabix index.

Match chromosome names to the loaded FASTA (`chr1` and `1` differ). For bigWig,
match chromosome lengths too. The app checks all plain-text records and the
contig tables in tabix/bigWig indexes before granting access. It cannot verify
the assembly identity of a BED/bedGraph from chromosome names alone: select
tracks from the same assembly and rebuild indexes after editing their data.
Keep BED/bedGraph intervals within the reference lengths and use finite numeric
bedGraph values. You inspect these tracks through the same authenticated,
loopback-only file grant as the primary reads/variants. Nothing leaves this
computer.

## Installed gene spans and symbol navigation

Library files also show the installed RefSeq gene-map for hg19 or hg38. Install
the tables explicitly with `wgsextract data get gene-map`, then reopen the library
file. The viewer reads `downloads/genes_hg19.tsv` or `downloads/genes_hg38.tsv` in the
configured reference library; the CLI's `microarray/` location is also supported. Missing
or invalid tables produce a notice with that command, without hiding the reads.

In **Position or RefSeq gene symbol**, enter an exact symbol such as `BRCA1`
and choose **Go**. Symbol matching ignores case. Each table loads once per open,
within an 8 MiB/100,000-row limit, and search uses an in-memory lookup.
Typing and searching do not scan files or contact public services.
The track shows each gene's combined span. The same `data get gene-map` download
also installs RefSeq transcript and exon models, `downloads/transcripts_hg19.bed.gz`
or `transcripts_hg38.bed.gz` with their tabix indexes; the viewer shows them as
the **RefSeq transcripts** track, read in indexed slices like any other file.
Libraries whose gene maps predate them show a notice naming
`wgsextract data get gene-map --ref LIBRARY`. The [gene page](gene-page.md) opens
the viewer at a gene with both tracks.

The reference's chromosome 1 length must identify hg19 or hg38 unambiguously.
Gene-map coordinates are 1-based inclusive; the viewer converts them for drawing.
Primary chromosome aliases (`chr1`/`1`, including X/Y and mitochondrial names)
are accepted only when one name matches the reference. Absent or ambiguous
contigs are reported and excluded from both drawing and search. Out-of-bounds
coordinates disable the gene track with a mismatch notice. Manual file selection
does not load installed gene maps; coordinate navigation remains available.

## Installed dbSNP common rsIDs and offline rsID search

Install common human rsIDs from NCBI dbSNP 157 (42 to 44 million variants per
build, about 450 MB each) from **Reference Data** (**Download dbSNP Common
rsIDs**) or with `wgsextract data get dbsnp`. That installs GRCh38, GRCh37 and
T2T-CHM13; add `--build hg38`, `--build hg19` or `--build t2t` for one. The
installer saves `downloads/dbsnp_common_<build>.vcf.gz` (+ `.tbi`) and builds
an offline SQLite lookup index `downloads/dbsnp_common_<build>.rsid.sqlite`.

NCBI last published a common-variant file for build 151. WGS Extract builds
these files from the full build 157 release: every variant dbSNP marks as
common, plus every rsID from the build 151 common files. An rsID that dbSNP has
since merged into another still finds its variant. NCBI has no build 157 file
for T2T-CHM13, so that set is converted from GRCh38. About 95% of the GRCh38
variants convert, and none are mitochondrial.

An installed build 151 file keeps working. **Reference Data** shows **Update
available** for it, and downloading again replaces it with build 157.

When present for the loaded reference build, the viewer automatically:

- loads the tabix-indexed `dbSNP` variant track alongside reads and other
  installed annotations;
- enables offline rsID search in the navigation box (`rs429358` jumps to a
  100 bp window centered on the variant, mapping NCBI/UCSC contig names
  automatically via `POST /api/viewer/rsid` on loopback only).

No external service is ever contacted during viewing or searching. Manual file
selection and remote sessions do not use the local rsID lookup database.

## Installed cytobands

Library files show a chromosome ideogram when their hg19/hg38 cytoband
resource is installed. Run `wgsextract data get cytobands --build hg19`
or `wgsextract data get cytobands --build hg38` using the same settings
file as the desktop, then reopen the file. The missing-data notice names the
required table and this exact command. Reads and coordinate navigation remain
available without an ideogram.

Only `downloads/cytobands_hg19.tsv` or `downloads/cytobands_hg38.tsv` under the
configured reference library is read. Tables load once per open within a 1 MiB/10,000-row
limit. Malformed, truncated, overlapping or incomplete tables are rejected.
The chromosome 1 length selects the build; `chr`/no-`chr` primary aliases must
match unambiguously, and bands must cover the full loaded chromosome length.
Absent/ambiguous chromosomes are reported and omitted. Manual file selection
does not load installed cytobands.

Validated bands reach igv's native ideogram through an in-memory chromosome
source, not a network URL or file grant. Whole-genome mode remains disabled.
The viewer performs no downloads, public lookup or
remote cytoband requests. For UCSC data terms, see
[offline cytobands](../../docs/reference-genomes.md#offline-cytobands).

## Open an extraction result

After a run, choose **Show in viewer** beside an existing BAM, CRAM or indexed
VCF/gVCF in the result summary. For **Extract custom**, a single coordinate
interval, chromosome name or position opens at the extracted locus. A chromosome
name covers its header length; `chr1:1000` covers base 1000 through the chromosome
end, matching samtools. Use `chr1:1000-1000` for one base. BED selections and multiple intervals
open at the reference's first chromosome; enter the interval you want to inspect.
The output must still lie inside the configured My Genomes library.

## Open a finding or haplogroup variant

A **Personal Report** result lists its findings, and an mtDNA haplogroup result
the variants Haplogrep found, below the metrics. **Show in viewer** on a row
opens the BAM, CRAM or VCF the run read at that variant's position: one base
for a substitution, every replaced base for a deletion, and a structural
variant's whole interval. The table shows the first 200 rows; the run's output
files list the rest.

- The row's chromosome opens in the matched reference's spelling: `chr1` and `1`,
  or `chrM` and `MT`, are the same chromosome. A position past the end of the
  chromosome, or a chromosome the reference lacks, shows "Position not found"
  instead of a view.
- ClinVar and ACMG findings come from an evidence VCF whose build (hg19 or hg38)
  the report records. They open only when the sample file's matched reference is
  that build, so a finding never opens at the same numbers on another build.
- Haplogroup positions are numbered on the rCRS mitochondrion. They open only
  when the matched reference's chrM is the rCRS, checked by its sequence (as on
  hg38, GRCh37 and the rCRS hg19 builds). hg19's Yoruba chrM and T2T's CHM13
  chrM number their bases differently (CHM13's is as long as the rCRS but starts
  576 bp further round), so those rows explain why instead of opening.
- A row without a single position (a haplogroup or a pharmacogenomic
  diplotype), or whose sample file is missing, has no index beside it, or lies
  outside My Genomes, shows a disabled **Show in viewer** with the reason. The
  app checks the file locally when the result appears; nothing is sent anywhere.

To check an unexpected variant, open its VCF or the aligned BAM/CRAM and enter
`chromosome:position-position`. Zoom out to inspect nearby reads and coverage.
Check both strands, mapping quality and clipping before interpreting a call.
The viewer does not query ClinVar when you click a read.

## Select files manually

1. In **Local reference FASTA and index**, select the installed `.fa`, `.fasta`
   or `.fna` and its matching `.fai` together. BGZF-compressed references
   (`.fa.gz`, `.fasta.gz`, `.fna.gz`) require both `.fai` and `.gzi` indexes,
   named after the complete filename (for example `reference.fa.gz.gzi`).
   If `.gzi` is missing, index the BGZF reference first, then select all three files.
   If missing, return to **Reference Genomes** and install the matching reference
   using its explicit download flow. The viewer never downloads it for you.
   CRAM requires the **exact** reference used for alignment, not just the same
   assembly name.
2. In **Reads, variants and their indexes**, select one or more tracks and indexes
   together:
   - BAM with `sample.bam.bai`, `sample.bai` or `sample.bam.csi`;
   - CRAM with `sample.cram.crai` or `sample.crai`;
   - bgzip-compressed VCF/gVCF (`.vcf.gz`, `.g.vcf.gz`, `.gvcf.gz`, or the
     equivalent `.bgz` suffixes) with its `.tbi` or `.csi`.
3. Enter a chromosome and **1-based, inclusive** interval, such as
   `chr20:1000-2000`, then choose **Open local files**.
4. Drag to pan, use the zoom buttons to inspect bases, or click a read or variant
   for details. Enter another interval in the position box to move.

Files remain on your disk. The browser reads indexed slices directly from the
manually selected files. Library files use authenticated HTTP Range reads from
the app's loopback-only Node backend. Neither workflow copies a whole-genome
BAM/CRAM or loads it whole into memory. A missing reference or index is reported
before opening a track. The app's file endpoints remain loopback-only; remote
server reads use the separate backend proxy below, not a LAN-accessible app or
phone endpoint.
The viewer opens in a separate in-app pane, so running jobs continue. Its frame
is kept outside the app's command-output renders; returning to the app closes
the selected files without interrupting jobs.

Select only matching references and indexes. Duplicate filenames are rejected;
open same-named files from different folders separately. Leaving or reloading
the viewer closes the selections. Files are not remembered between visits.

## View files on a remote server

This optional connection is available on the local desktop **Genome viewer**
page in both New UI (`/next/viewer`) and Classic, and is also linked from
**Settings → Network** in New UI. It is hidden when viewing the app remotely,
and contextual launches from a person’s page or saved job result still use only
local files and never offer remote viewing.

The desktop can read selected files from a running WGS Extract HTTP/JSON server.
Other app operations still use the bundled local job server. Configure the
remote server's default-off viewer endpoint and allowed roots as described in
[server mode](../../docs/server.md). Use a TLS reverse proxy with an
operator-provided certificate or a trusted encrypted tunnel. The app validates
HTTPS certificates and refuses redirects; it never installs or configures TLS.

The remote CLI server can serve viewer files on Linux, macOS and Windows. On
Windows, use direct paths on local drives. The server does not accept UNC
paths or mapped network drives, and it will not follow symlinks, junctions or
other reparse points.

1. In a private editor, create a `config.toml` containing the server's URL and
   current bearer token:

   ```toml
   url = "https://genomes.example/v1"
   token = "the-current-server-token"
   ```

   Keep this file readable only by you. Get the token through a private channel,
   not a URL query parameter. A server restart creates a new token, so update
   this file and choose it again.
2. Expand **View files on a remote server** and choose
   **Choose remote server config.toml**. The desktop's native file dialog sends
   that file only to the backend. The backend stores a private copy at
   `RemoteViewer/config.toml` in the app's Application Support folder, outside
   served bundle files. The browser and viewer receive only the displayed URL
   and an opaque connection identifier. Choosing or restoring a configuration
   does not contact the remote server.
3. Check the displayed **Destination**. Enter absolute server-side paths for the
   BAM/CRAM/bgzip VCF, its BAI/CRAI/TBI/CSI index, and the exact matching FASTA.
   The server also reads the FASTA's adjacent `.fai` and, for BGZF FASTA, `.gzi`.
   All of these files must lie inside the server's guard roots.
   Remote viewing does not infer an assembly or run a remote header tool.
   Select the exact alignment reference for CRAM and the matching data index.
4. Enter a **1-based, inclusive** interval. Read the transfer disclosure and check
   its consent box, then choose **Connect and view remote file**. Only this action
   sends the selected paths and range requests to the displayed destination.
   Unencrypted HTTP shows a warning: traffic observers can read the server token,
   paths and genomic bytes.

The backend authenticates HEAD/Range requests to the chosen server and issues
revocable grants for only the selected files. The viewer uses opaque same-origin
URLs and a file-only grant token; it never receives the general server token.
Streaming uses backpressure and rejects unexpected lengths/ranges. Whole-file,
suffix and open-ended reads have a 32 MiB fallback limit; closed ranges can
stream larger bins. A `HEAD` without a `Range` reports the full size of a file
of any size; ranged `HEAD`s follow the same limits as ranged reads. Byte
offsets reveal genomic access patterns to the selected server. The backend
forwards neither cookies nor Set-Cookie and follows no redirects. The server,
not the app's local library settings, guards remote paths.

Leaving the viewer revokes its file grants. **Forget server and revoke access**
also removes the saved backend credentials and aborts active proxy transfers.
Choosing another configuration invalidates earlier grants. Closing the viewer
does not cancel analyses on the local job server.

## Current limits

Locus jumps unsubscribe obsolete ruler-sweep listeners so previous igv viewports
and their decoded-read/canvas references can be collected. In-flight reads may
finish before collection. The pinned igv.js 3.8.10 build contains a local repair
for this upstream lifecycle bug; it does not disable live ruler navigation or
evict the active locus. Memory still depends
on the current locus's read depth and igv's bounded decoder/reference caches,
not the number of earlier jumps.

Developers can check repeated BAM/CRAM jumps in an installed offline Chromium
with `node gui/app/scripts/verify-viewer-offline.mjs --memory --out out/viewer-memory
--chromium /usr/bin/chromium` from the repository root. This uses tiny synthetic
genomes and installed samtools/bcftools; it downloads nothing.
The Linux GUI CI job provisions cached fixture tools and Chromium and requires
this check directly, so missing prerequisites fail CI. Unprepared local Node
test runs skip it with a prerequisite explanation. The browser uses its normal
temporary directory; fixtures and evidence stay under `--out`. On timeout the
test freezes new launches, kills the runner, verifier and Chromium process
groups, and waits for shutdown. Failed checks retain their output for diagnosis.

rsID lookups and individual finding/haplogroup links remain
[follow-up work](https://github.com/WGSExtract/wgsextract-cli/issues/1148). Remote
viewing currently accepts one primary track and a manually selected reference;
installed local gene spans and cytobands do not load for remote files. Context
menus and external links inside igv are disabled, including BLAT.
Read and coverage popups never query ClinVar or other online services. File
fields, including VCF INFO values, are shown as text, never interpreted as HTML.

For an unexpected variant, inspect reads in this built-in viewer rather than
installing desktop IGV. The interpretation guidance in lessons still applies:
look for coverage loss, strand bias, clipping and low mapping quality; a visual
check is not a clinical diagnosis.

igv.js 3.8.10 is MIT-licensed. Its notice ships alongside the vendored library in
`app/web/vendor/igv/LICENSE`.

## Local file endpoint

An authenticated `POST /api/viewer/open` accepts a library file `path`, optional
`locus` and an optional `tracks` array (up to 16 supplemental local paths).
It creates a bounded, idle-expiring grant for those files, their indexes and
the matching installed reference and indexes. The embedded viewer receives
only that read-only grant, never the main app's API token.
The response also contains bounded, validated installed gene and cytoband
features and notices; these tables receive no file grants and need no extra
lookup endpoint. It maps the locus's contig to the reference's spelling and
returns `locusNotFound` or `mitoNotRcrs` instead of a session it cannot show.
An optional `build` (`hg19` or `hg38`) must match the reference's build, else
it returns `buildMismatch`.
An authenticated, loopback-only `POST /api/viewer/check` takes up to 16
`paths` and answers each with `ok` or the problem (outside the library,
missing, unindexed) a result row shows; it grants no bytes.
`GET /viewer-data/<session>/<file>` requires the grant's
`x-gfc-viewer-token` header; query-string credentials are not accepted.
Responses use `Cache-Control: no-store`; there is no directory listing or CORS
permission. Both socket endpoints must be loopback addresses, and the normal
Host/Origin checks still apply even if the app itself binds a LAN interface.

Both the requested path and canonical target must remain in the same configured
library root. Traversal and escaping symlinks are refused, each read rechecks
the roots, and replaced or modified files require reopening. A single byte
range returns `206`; malformed, multiple or out-of-bounds reads return `416`.
Full, suffix and open-ended requests are limited to 32 MiB for indexes and
metadata; an un-ranged `HEAD` returns `200` with the full `Content-Length` for
any size, since it sends no body. Explicit `bytes=start-end` ranges may exceed
this limit: high-depth mitochondrial BAI bins can span more than 32 MiB even
for a small locus. The server streams these ranges with backpressure and a
64 KiB read buffer; it does not buffer the entire response. The browser still
needs memory to decode the indexed region. Closing the pane revokes its grants;
unused grants expire after an hour. No sample paths, loci, tokens or byte-read
logs are sent to any external service.

## Repeat the offline browser check

From `gui/app/`, after preparing the locked CLI environment and running
`npm run build`, run:

```sh
node scripts/verify-viewer-offline.mjs --out ../../out/viewer-check
```

Add `--genes` to exercise installed gene spans, case-insensitive navigation and
the missing-table notice. This generates a synthetic chromosome 1 padded with
N bases to the hg38 length (about 242 MiB on disk) and real matching indexes;
it does not download a reference or measure whole-genome performance.

Use `--chromium /path/to/chromium` for an installed browser, or `--cli-root PATH`
to reuse another prepared checkout's CLI runtime. The check validates installed
samtools and bcftools; it does not install tools or download data.

The check copies `tests/fixtures/vep_rs/genome.fa`, a synthetic 3 kb reference,
into the output directory and uses real samtools/bcftools to build matching BAM,
CRAM and VCF fixtures. Chromium opens each track, moves between loci and checks
the missing-CRAM-reference state. It also runs a region extraction through the
app and follows **Show in viewer** to that locus. It opens a locus spelled
`chr1` on the fixture's `1`, then follows a report finding's row link and an
rCRS haplogroup row; only that report run is replaced, by a result document
naming the real BAM. The request interceptor blocks
requests outside the app's loopback origin; any attempted external request,
console error or CSP violation fails the check.

`library-browser-proof.json` records HTTP status, Content-Range and bytes for
each file request. The large-file case uses a **4 GiB sparse BAM**, with valid
indexed blocks at its start, to catch whole-file reads without storing 4 GiB.
This tests indexed access, not whole-genome rendering performance. Screenshots,
the byte log and the isolated app workspace stay under `out/`.
For an existing multi-GiB biological BAM, use `verify-viewer-library.mjs` against
a running app with matching installed references; its `--fixtures`, `--vcf`,
`--large-bam`, `--locus` and `--next-locus` arguments select local inputs.
The standalone checker works in Basic mode and does not run extraction commands.
Only the self-hosted isolated setup passes `--config` to enable the
missing-reference and extraction-result checks; do not use that option against
an app containing your own settings or outputs. Add `--read-only` to the
self-hosted command to verify the standalone Basic-mode path without extraction.
