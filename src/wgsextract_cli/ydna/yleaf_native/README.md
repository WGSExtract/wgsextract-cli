# Native Yleaf

Derived from [Yleaf](https://github.com/genid/Yleaf) v4.1.6 (GPL-3.0-or-later).
`provenance.json` is the authoritative upstream tag/commit. See the repository
`NOTICE` for authorship and the Ralf et al. (2018) citation
([doi:10.1093/molbev/msy032](https://doi.org/10.1093/molbev/msy032)).

## Interface and behavior

`analysis.analyze()` accepts single-sample VCF/BCF, indexed BAM or CRAM, a build
(`hg19`, `hg38`, `t2t`), tree (`yfull`, `ftdna`, `isogg`) and
optional reference FASTA. The CLI exposes the same settings through
`lineage y`. Align FASTQ with `wgsextract reads align` first; the old
`--yleaf-path` and `--extra-args` are replaced by native typed flags.

The adapter calls only the existing samtools/bcftools tools, not Yleaf.
No tools or full reference genomes are automatically installed/downloaded.
Native Yleaf reads only primary-Y coordinates. The GRCh38 marker tables from
YFull/YBrowse 14.06.0 and the pinned Yleaf v4.1.6 YFull v10, FTDNA and ISOGG
panels (including the ancient variants) contain no markers on
`chrY_KI270740v1_random` (`KI270740.1`). Reads or VCF records on that scaffold
are not used in native Yleaf calls. A custom `--pos-file` must also use
primary-Y coordinates; positions on different contigs are not interchangeable.

CRAM requires the matching reference. VCF block expansion also needs
the matching reference (`--ref`, or the configured reference library).
An incompatible detected FASTA/build combination is rejected, including when
`--build` overrides input metadata; pass a matching `--ref` explicitly.
Absent VCF markers remain unknown unless inside an explicit reference block
with reference GT, passing filters, and block-wide MIN_DP meeting `--min-reads`.
GQ-based reference evidence also requires GQ meeting `--base-quality`.
bcftools gVCF blocks use the shared depth-only evidence model: they do not
carry block GQ, even when their variants do. The `##wgseReferenceEvidence`
quality model, bcftools' gVCF command header, or a VCF without a GQ declaration
identifies depth-only evidence. All-sites VCFs supply explicit REF calls.
Variant-only files emit `y_reference_evidence_missing`: results may be
incomplete; prefer a gVCF or all-sites VCF. `--no-ref-inference` disables
block expansion. GT-only files without depth fail evidence QC; mixed Y
genotypes are unknown, and AD majority uses all allele depths.

`--assume-reference` (API `assume_reference=True`) explicitly restores upstream
Yleaf's assumption that absent VCF markers match `--ref`. It is unsafe for
variant-only or low-coverage files and can bias results toward the reference
genome's lineage. It emits `y_reference_assumed`, records the opt-in in
`run.json`, requires VCF input and a reference, and cannot be combined with
`--no-ref-inference`. Observed REF/END spans are reserved, including deletions
and failed/no-call interiors; overlapping evidence uses the shared precedence
and Clair3 deletion-shadow rules. Observed positions are never replaced.
Assumed rows retain zero observed reads in the marker reports; their explicit
compatibility flag, not invented coverage, permits them through read QC.
If all reference evidence fails QC, the incomplete-evidence warning still applies.

Outputs in `<outdir>/yleaf/`:

* `hg_prediction.hg`: upstream-compatible TSV, including QC1/QC2/QC3/counts.
* `<sample>/<sample>.out`, `.fmf`, `.info`: observed/inferred and filtered markers.
* `run.json`: upstream code/data tag, commit, build, the tree's id, name,
  version, date, license and source, ancient-panel/QC settings, and the selected
  marker panel's identifier and SHA-256 (including custom panels).
  `prediction_marker_counts` records derived and ancestral counts for the
  terminal branch and for the path from that branch to the root (null for no
  call). Built-in FTDNA/ISOGG runs also record the independently verified
  polarity module, its SHA-256, correction count and build audit.

Calls and QC values preserve v4.1.6 behavior, including recurrent-site and
approximate-placement exclusions, 60% node consensus, deepest passing node,
FTDNA's missing-ancestor policy and v10's use of the v14 QC1 expectation tables.
Marker names in the final display are sorted (upstream uses unordered sets);
marker-row and filtered-row ordering/number formatting may differ. No user
directory is recursively deleted. Only the current prediction file is replaced.

## Trees

`trees.json` is the registry of built-in trees. Each entry gives the name,
version, release date, license, source and (`terms`) where and when the
source's published terms were checked; the builds it covers; where its
tree JSON and marker tables are (`{build}` stands for the build); and its QC
profile, Yleaf's QC1 backbone check (see `qc` in `trees.json`). The CLI prints
the tree's name and version with each result; JSON results carry them in
`details["tree"]`, and `run.json` records them with the marker table's
SHA-256. The config.toml setting `y_tree` picks the default tree.

| `--tree` | Tree | Version | Markers from |
|---|---|---|---|
| `yfull` (default) | YFull YTree, CC-BY-4.0; YBrowse positions, CC-BY-SA (version not stated) | see `trees.json` | data modules built by `scripts/build_yfull_tree.py` |
| `ftdna` | FamilyTreeDNA Y-DNA tree; no licence published | 2026-03-26 | Yleaf v4.1.6 data |
| `isogg` | ISOGG Y-DNA tree; "All Rights Reserved" | 2020-07 SNP table, 2023-08 index | Yleaf v4.1.6 data |

The `yfull` tree comes as two data modules, built reproducibly from a YFull
[YTree](https://github.com/YFullTeam/YTree) release and a
[YBrowse](https://ybrowse.org) SNP snapshot. They are separately licensed and
are not part of the GPL program:

| Module | Contents | Licence |
|---|---|---|
| `yfull-tree` | Yleaf's `tree.json`, `LICENSE-YTree.md` | CC-BY-4.0 (YFull) |
| `yfull-ybrowse-positions` | hg19, hg38 and T2T marker tables (`new_positions.txt`, `new_positions_ancient.txt`), `NOTICE-YBrowse.md` | CC-BY-SA, version not stated (YBrowse) |

Each module has its own `build_info.json` and SHA-256 pin in `trees.json`, is
hosted on the `yleaf-yfull-v<version>` release, and is verified into
`<reference_library>/yleaf/modules/<module>/<sha256>/` the first time a run
needs it, with a one-line licence notice. Keying the folder by the pin lets a
same-version repack install beside the earlier one. The positions module is
fetched only when a run uses its marker tables: `--tree yfull` with `--pos-file` needs only
the tree, and other trees need neither. The other trees and Yleaf's QC1
backbone tables still come from the Yleaf data cache. Versions before #503
used one combined pack in `<reference_library>/yleaf/trees/yfull/<version>/`
(release `yleaf-tree-yfull-v<version>`); that folder is no longer read and can
be deleted.

### Independently audited polarity

Yleaf's FTDNA/ISOGG marker tables contain ancestral/derived reversals (#1168).
Our packager copies those upstream tables byte-for-byte; they are not errors
in WGS Extract's YFull converter. A separately downloaded `y-polarity` module
supplies corrections from the pinned 2026-11-05 YBrowse snapshot. No FTDNA or
ISOGG tree/table is modified or republished.

`scripts/build_y_polarity.py` builds this module offline from the exact Yleaf
tables and the YBrowse snapshot already published on the YFull data release.
It requires one independent single-base site with the same SNP name, position
and reversed allele pair **and compatible branch placement**. A reversal on a
sister branch can describe the same genotypes and must not be flipped.
YBrowse's named branch must uniquely resolve to the source node or an ancestor,
using native node names or unambiguous shared ISOGG marker placements (name,
position and allele pair; recurrent sites excluded). Approximate or unplaced
labels alone cannot establish placement. For hg19/T2T, the lift must reproduce the target
position and alleles, with reverse-strand complementation. Recurrent sites,
ambiguous names (including names shared with an indel), missing SNPs, different
positions and different allele pairs are reported in `build_info.json`, not
guessed. Every proposed correction also
must leave the build's reference derived on its known lineage and ancestral
off it: R-M343/R1b for hg38/hg19, J-M267/J1 for T2T. Unresolved reference
descendants, ambiguous ancestry and reference mismatches remain uncorrected.
The reference chrY identities and source tree digests are recorded.
FTDNA's bundled JSON also contains marker-free legacy BT/CF/DE overlay links
into native branches. For the audit, a duplicate parent is removed only when
the alternative is the unique SNP-named parent represented in the source
marker table; other ambiguous parentage is refused. Excluded overlay edges
are counted separately in `tree_audit`.
The runtime checks the source
table's SHA-256 before interpreting it. With a distinct ancient table, damage
filtering follows correction and excludes entire positions, so a recurrent
site cannot become unique evidence. ISOGG uses the same table in both modes.
`--pos-file` and custom trees bypass this module.

The module is CC-BY-SA (version not stated), Thomas Krahn YSEQ, and contains
only YBrowse-derived allele corrections, its input digests and attribution.
First use of FTDNA/ISOGG requires an explicit `--download` if it is missing;
both trees reuse the same verified module offline. `run.json` preserves the
original table digest and separately records the correction module digest and
audit. A changed module pin also invalidates the Y-lineage step on resume.

To regenerate the correction asset, run the builder with `--data` pointing to
the pinned Yleaf cache, `--chains` to a reference library with reference
bootstrap v1, `--ybrowse` pointing to the archived YBrowse snapshot,
`--ref-hg38`, `--ref-hg19` and `--ref-t2t` pointing to indexed reference FASTAs,
and `--output out/y-polarity`. Compare the resulting tarball's SHA-256 with
`trees.json` before publishing. Upload the tarball and `build_info.json` to a
non-latest `yleaf-polarity-v<N>` data release; publish that data release before
using its browser-download URL. The application PR can remain draft.
For changed inputs, use a new data-release version and update the manifest
only after reviewing the audit and public-sample before/after results.
Version 1 contained incorrect flips from name/coordinate-only matching and
is superseded by version 2; do not use version 1. Version 3 lifts with
reference bootstrap v1's Ensembl and T2T chains.

Version 3's pinned-input audit accepts:

| Source | hg38 | hg19 | T2T |
|---|---:|---:|---:|
| FTDNA | 56 | 56 | 483 |
| ISOGG | 3 | 2 | 25 |

FTDNA hg38 leaves 101 branch disagreements, 4 reference-path contradictions,
2 off-path contradictions and 4 unresolved reference descendants unchanged.
T2T retains strand-complemented corrections while leaving 3,989 other allele
disagreements unchanged. Upstream's T2T tables were lifted with a different
chain: where the T2T consortium's chain places a marker elsewhere (15,062
FTDNA rows) or not at all (8,415), no correction is made, so version 3 makes
fewer T2T corrections than version 2 (FTDNA 792, ISOGG 41).

With version 2, full-chrY HG00096 (R-CTS110) and HG002 (J-FT299855) retained
their calls: each gains 54 derived CT markers and one corrected
ancestral off-path T marker, with no derived-to-ancestral change on its own
path and no ancestral-to-derived change off it.

The YFull builder also audits polarity against each reference's known lineage:
R1b for hg19/GRCh38 and J1 for T2T-CHM13v2 chrY. Override these with
`--ref-haplogroup-hg19`, `--ref-haplogroup-hg38`, or `--ref-haplogroup-t2t`
for a different FASTA. A broad haplogroup cannot resolve its descendants;
recurrent positions and ambiguous ancestry cannot establish polarity either.
This audit runs before reference filtering, so a shared position is still
counted as recurrent even if one row is later discarded. It is recorded in
`build_info.json`, never used to silently flip reference-matching alleles.

Each SNP group on a branch (`/`-separated aliases) becomes one marker when its
aliases name exactly one GRCh38 chrY single-base substitution in YBrowse.
hg19 positions are lifted with Ensembl's GRCh38_to_GRCh37 chain and T2T
positions with the T2T consortium's grch38-chm13v2 chain, both as reference
bootstrap v1 ships them (alleles are complemented on reverse-strand blocks).
A marker is kept only when the lift is unique and the target reference base is
the ancestral or derived allele. The ancient
tables drop C>T and G>A markers, as upstream does.

Each module's `build_info.json` records its exact inputs: the YTree commit and
ZIP read from it (an uncommitted ZIP is refused); for the positions module
also the YBrowse snapshot's SHA-256 and its archived copy on the release, the
chains, and each reference's chrY name, length, MD5 and SHA-256. The
YBrowse-derived positions are attributed "CC-BY-SA Thomas Krahn YSEQ (2022)."
and shared under the same terms (`NOTICE-YBrowse.md` in the module). That
grant names no CC-BY-SA version; the version question in the top-level
README's yBrowse section still applies. No YBrowse-derived data is in this
repository or the wheel.

### Your own trees

A custom tree is a Yleaf-format tree JSON, which maps each node to its
children starting from `ROOT (Y-Chromosome "Adam")`, plus a marker table for
each build. A marker table has Yleaf's seven tab-separated columns:
chromosome, marker, haplogroup (a node of the tree), position, mutation,
ancestral and derived. For a one-off run, pass the files with
`--tree-file tree.json --pos-file markers.txt`. To keep a tree, add it to
config.toml after the top-level settings, and select it with `--tree mytree`
or `y_tree = "mytree"`:

```toml
[y_trees.mytree]
name = "My Y tree"            # default: the id
version = "2026-01"           # required
date = "2026-01-15"
license = "CC-BY-4.0"         # default: unspecified
source = "https://example.org/mytree"
tree = "trees/mytree.json"    # relative to config.toml's folder
positions.hg38 = "trees/mytree_hg38.txt"
positions.hg19 = {url = "https://example.org/mytree_hg19.txt", sha256 = "<64 hex digits>"}
positions_ancient.hg38 = "trees/mytree_hg38_ancient.txt"  # optional
qc = "none"                   # or yfull, ftdna, isogg
```

A file is a local path, or `{url, sha256}` for a download; a local path can
also pin a `sha256`. A download is fetched once into
`<reference_library>/yleaf/trees/custom/<sha256>/` and refused if its SHA-256
differs, so a changed upstream file can't alter calls unnoticed. Before a run,
the tree and the marker table the run uses are checked (only that table is
fetched; `--ancient` needs a `positions_ancient` table for the build). The JSON
must start at the root, and each node must have one parent. Each marker row
needs seven columns, a chrY chromosome, a positive position, and two different
A/C/G/T alleles, and must name a node of the tree. A `[y_trees.<id>]` table
can't reuse a built-in tree's id. An error gives the file, line and fix. `qc = "none"`, the default
and the only choice for `--tree-file`, skips Yleaf's QC1 backbone check (QC1
is scored 1). A QC profile is accepted only if most of that profile's
backbone groups are nodes of the tree; it suits a newer release of the same
tree, such as a YFull tree built with `scripts/build_yfull_tree.py`.

Sources and their licenses:

* **YFull**: the YTree is CC-BY-4.0. The built-in `yfull` modules are
  downloaded at run time, pinned by SHA-256. For a newer release, build the
  modules (below)
  and register its `tree.json` and `<build>/new_positions.txt` as a custom
  tree with `qc = "yfull"`.
* **FamilyTreeDNA**: FTDNA's public haplotree is under its
  [copyright policy](https://www.familytreedna.com/legal/copyright-policy),
  which allows personal, non-commercial use but no modification or
  redistribution without written permission. WGS Extract therefore neither
  downloads nor converts it. The built-in `ftdna` tree is the one in Yleaf's
  data release. You may register a Yleaf-format FTDNA tree that you made
  yourself, for your own use.
* **ISOGG**: the built-in `isogg` tree comes from Yleaf's data release.
  ISOGG's tree pages say "Copyright 2019. International Society of Genetic
  Genealogy. All Rights Reserved." and publish no licence.
* **LiftOver chains**: upstream Yleaf's data folders also hold liftOver
  chain files. Native Yleaf never reads them, so `scripts/sync_yleaf.py`
  leaves them out of the packs. Chains an older pack installed are left in
  place and ignored.
* **theytree.com**: not supported. WGS Extract doesn't fetch or redistribute
  it, because it has no known export or license
  ([#584](https://github.com/WGSExtract/wgsextract-cli/issues/584)). A tree
  file you obtained yourself can be registered like any other.

### Refreshing the YFull tree

1. Clone [YFullTeam/YTree](https://github.com/YFullTeam/YTree) and download
   YBrowse's `snps_hg38.csv` into `scratch/`. Have indexed hg38, hg19 and T2T
   (CHM13v2.0) FASTAs, a reference library with reference bootstrap v1 (for
   its `GRCh38_to_GRCh37.chain.gz` and `grch38-chm13v2.chain`) and the Yleaf
   v4.1.6 data cache at hand.
2. Build both modules and review `build_info.json`'s counts (capture under
   `out/`). The tarballs are byte-reproducible from the same inputs:

   ```sh
   pixi run python scripts/build_yfull_tree.py --ytree scratch/YTree \
     --version 14.06.0 --ybrowse scratch/ybrowse/snps_hg38.csv --ybrowse-date 2026-11-05 \
     --chains <reference_library> \
     --ref-hg38 hs38DH.fa.gz --ref-hg19 hg19.fa.gz --ref-t2t chm13v2.0.fa.gz \
     --major-tables <reference_library>/yleaf/v4.1.6/hg_prediction_tables/major_tables \
     --output out/yleaf-yfull/14.06.0
   ```

3. Benchmark the tree against the previous tree on male WGS with known
   haplogroups (for example 1000 Genomes, Poznik et al. 2016).
   Rebuilding the same tree version (new chains, say) takes `--release N`,
   which names the release `yleaf-yfull-v<version>-<N>`.
4. Create a draft, non-latest release `yleaf-yfull-v<version>` with the files
   listed in the output's `SHA256SUMS` (each module's tarball and
   `<module>-<version>.build_info.json`, `LICENSE-YTree.md`,
   `NOTICE-YBrowse.md` and the YBrowse snapshot
   `ybrowse-snps_hg38-<date>.csv.gz`) and `SHA256SUMS` itself, check the
   assets, then publish it with `--draft=false --latest=false`.
5. Rerun with `--write-manifest`, which updates `trees.json`, and commit.

## Engine choice

Native Yleaf is the only Y-haplogroup engine. In November 2026 (#359) it was
benchmarked on 36 1000 Genomes males (30x and downsampled to about 6x, against
Poznik et al. 2016) and on GIAB HG002/HG003, against
[yallhap](https://pypi.org/project/yallhap/) 1.0.1 and
[ybyra](https://github.com/tpinotti/ybyra) v0.6.0:

- Yleaf with YFull 14.06.0 and ybyra placed all 72 runs consistently with the
  published calls; yallhap misplaced one Q sample into R-M269 at both depths.
- Call depth was similar. yallhap or ybyra went one level deeper on 2-3
  samples, where Yleaf's 0.95 QC2 rule rejects a node whose YFull equivalents
  include SNPs that YBrowse assigns to an unsplit subclade. Yleaf was deeper on
  more samples than either.
- Yleaf was about 8x faster than yallhap and 10-15x faster than ybyra, and used
  0.5 GB against yallhap's 3.9 GB.
- yallhap is PolyForm Noncommercial and cannot ship with this GPL code. ybyra
  is a Snakemake workflow with an older bundled YFull 13 tree.

Neither is a clear improvement, so no optional `--engine` was added. The full
results are in the issue.

## Data cache

`data_manifest.json` pins archive URLs, sizes and SHA-256 digests, and the digest
of every extracted file. Assets are hosted on this repository's dedicated
`yleaf-data-v4.1.6-2` release (a repack of v4.1.6 without upstream's liftOver
chains), not in the wheel or GUI bundle. Only the selected
build and prediction tables are lazily downloaded into
`<reference_library>/yleaf/v4.1.6/`. Downloads use the reference-library
resumable, checksum-verifying downloader. Archives are staged under that
library and only manifest-listed regular files are accepted. A lock serializes
publication; cached files are reverified, with corrupt/missing tables repaired.
A valid cache works offline; an uncached offline run reports what is missing.

## Upstream updates

1. Clone/fetch upstream **outside the package**, e.g. into `scratch/Yleaf`, and
   fetch the new upstream tag. Keep the old base commit available locally.
2. Run (capture review output under `out/`):

   ```sh
   pixi run python scripts/sync_yleaf.py --upstream scratch/Yleaf \
     --tag vNEXT --output out/yleaf-native/vNEXT
   ```

   The script diffs the prediction, tree, extraction/constants source against
   the recorded base and reports data changes. It creates deterministic gzip
   tarballs per build and prediction directory, leaving out upstream's
   liftOver chains, a source-pinned file/archive manifest, `SHA256SUMS` and
   the upstream GPL license. `--release N` repacks the same tag as
   `yleaf-data-vNEXT-<N>`.
3. Review/port algorithm changes, preserving original attribution. Run focused
   tests, upstream parity (below), and real male WGS parity for each build.
   Only then repeat with `--write-manifest` to update package data pins and
   the single authoritative provenance record. Do not silently advance a
   provenance tag without reviewing the code diff.
4. Create a **draft**, non-latest data release:

   ```sh
   gh release create yleaf-data-vNEXT out/yleaf-native/vNEXT/* \
     --draft --target main --title "Yleaf data vNEXT" \
     --notes "Unmodified Yleaf tables; upstream source/tag/commit and GPL license in assets."
   ```

   Check uploaded draft assets with `gh release download` and `SHA256SUMS`.
   Draft browser-download URLs are not public: publish with
   `gh release edit yleaf-data-vNEXT --draft=false --latest=false`, then test
   `ensure_data()` with an empty isolated reference library against the public
   URLs for **each** build. Leave the data release non-latest so application
   installers never mistake it for a software release.
5. Commit the reviewed code, provenance and manifest together. Publish parity
   evidence without local input names or paths.

## Parity checks

The normal test suite uses tiny synthetic tables without network access.
Additional opt-in comparisons (no download on absent inputs):

```sh
pixi run pytest -c pyproject.toml tests/test_yleaf_native.py --basetemp=out/yleaf-native/pytest \
  --yleaf-upstream scratch/Yleaf
pixi run pytest -c pyproject.toml tests/test_yleaf_native.py --basetemp=out/yleaf-native/pytest \
  --yleaf-parity-output out/yleaf-native/upstream/sample \
  --yleaf-library out/yleaf-native/library/yleaf/v4.1.6
# Also rerun extraction (same original input/build and upstream QC defaults):
pixi run pytest -c pyproject.toml tests/test_yleaf_native.py --basetemp=out/yleaf-native/pytest \
  --yleaf-parity-output out/yleaf-native/upstream/sample \
  --yleaf-library out/yleaf-native/library/yleaf/v4.1.6 \
  --yleaf-parity-input out/yleaf-native/sample.bam --yleaf-parity-build hg38
```

The first compares scoring with the tagged upstream implementation. The second
replays an upstream marker table and compares haplogroup, all QC values and
QC-relevant marker counts. Supplying the original input/build additionally
compares full extraction `.out`/`.fmf` rows normalized for numeric serialization
and order. Add `--yleaf-parity-ref` for CRAM or VCF reference inference; without
it, VCF parity disables reference inference. With a VCF and reference, the
extraction parity test opts into `assume_reference=True`. The unordered, truncated final
marker display is excluded; complete marker tables are compared instead.
