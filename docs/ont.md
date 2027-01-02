# Oxford Nanopore

`reads align` and `reads realign` detect ONT from `@RG PL:ONT` or UUID read names in
BAM/CRAM/FASTQ (including gzipped FASTQ). Read groups take precedence; mixed
platforms are not assigned one platform. An explicit `--platform` overrides
detection.

For FASTQs with inconclusive names (including SRA-renamed reads), detection
samples at most 4096 reads, 4 MiB compressed and 16 MiB decoded, including
gzip/BGZF files. A median length below 1 kb keeps the previous short-read
defaults, including renamed 301 bp Illumina and 400/600 bp Ion Torrent reads.
FASTQ and compression are recognized by content, not filename; wrapped
sequence and quality lines are supported. Named pipes are left untouched until
alignment stages them. Longer reads use ONT header tags (`runid=`, `ch=`, `start_time=`,
`basecall_model_version_id=`), or PacBio consensus tags (`rq=` of at least
0.99; otherwise `np=` of at least 2). Conflicting tags are not resolved by
guessing. Without tags, a HiFi-like quality profile (mean Q30 or higher,
at least 90% of bases Q30+, some qualities above ONT's Q50 cap) selects PacBio
HiFi. A short-read tail does not disqualify an otherwise high-quality HiFi
sample. These are conservative heuristics,
not instrument identification: low-quality ONT and PacBio CLR can overlap.
Ambiguous long reads are refused: pass `--platform ont`, `--platform hifi`
or `--platform clr`. Both paired FASTQs are checked; conflicting evidence is
refused. Explicit `--platform` still wins.
For known short-read data above the conservative 1 kb cutoff,
choose `--platform illumina` explicitly.

The sample workspace's platform fact records the method, confidence and sampled
statistics (median and N50 length, mean/max Q, p90/p10 length spread and sample size).
The result manifest includes the same evidence under
`provenance.params.platform_detection`. Samples are cached per file revision;
replacing a FASTQ invalidates its evidence. BAM/CRAM detection is unchanged.
FASTQ facts also hash the entire bounded input prefix used for detection, so
same-size edits outside the usual first/middle/last-MiB fingerprint windows
invalidate the cached evidence.
An override is recorded separately as `effective_platform`; it never erases
the detected method or statistics, including inconclusive (`Unknown`) samples.
Native read-name evidence is independent of parsing the sequence/quality sample,
so empty or malformed sample records cannot erase a recognized ONT UUID.
Conclusive names do not require a length/quality sample.
Zero-length records are excluded from sampled statistics; full FASTQ validation
still reports invalid input before mapping.

A BAM/CRAM whose read groups name several platforms (ONT and Illumina reads
merged, say) is reported by `info` (the `Platforms` line, `platforms` in the
manifest's metrics and details, warning `mixed_platforms`). Commands whose
defaults depend on the platform refuse it unless an option chooses:
`reads align`/`reads realign` (`--platform`), `call small --caller deepvariant` (`--model-type`, `--ont`
or `--pacbio`), `call sv` (`--caller`, `--ont` or `--pacbio`) and `health repeats`
(`--caller`); `call small --caller clair3` calls `PL:ONT` read groups only. Other callers
(`call small`, `call small --variants indel`, `call phase` and the like) and `methylation pileup`
warn `mixed_platforms` and carry on. Or split the reads by read group with `samtools split` and process
each platform separately.

ONT and PacBio FASTQs gain automatic long-read alignment defaults, as does
`reads realign` of single-end PacBio BAM/CRAM. Native PacBio `m84…/…/ccs` names
select HiFi/CCS (`map-hifi` with minimap2), not CLR; `reads align` may use pbmm2
when installed, just as for PacBio BAM input. Ultima- and MGI-named FASTQs, paired
`PL:PACBIO` and `PL:DNBSEQ` BAMs retain the previous Illumina alignment
defaults unless `--platform` is explicit. The pre-existing
BAM/CRAM `PL:ULTIMA` automatic path is unchanged. Other detected platforms
may be reported, but reporting does not select their alignment workflows.

CPU ONT alignment uses minimap2 `map-ont`, carries `MM`, `ML` and `MN` through
`samtools fastq -T MM,ML,MN,pi` and `minimap2 -y`, and soft-clips supplementary
alignments (`-Y`) so the modification coordinates still describe the full read.
Sorting retains these tags. Long reads from a BAM/CRAM keep its read groups'
descriptions (`DS`, where Dorado names its `basecall_model` and
`modbase_models`, and PacBio its `READTYPE`) in the new read group, so
`call small --caller clair3` can still choose its model from them.
For PacBio FASTQs, `--platform clr` records `READTYPE=SUBREAD` and
`--platform hifi` records `READTYPE=CCS`. Detected PacBio FASTQs get no `READTYPE`.
`call small --caller deepvariant` chooses its PACBIO model only when every read
group says `READTYPE=CCS`. It refuses any `READTYPE=SUBREAD` (CLR) read group,
even with `--pacbio`, a platform override or another platform's reads; split those reads out with `samtools split`. If read groups
name no type, pass `--pacbio` for reads you know are HiFi.
FASTQ input first passes through `samtools import -T MM,ML,MN,pi`, so ordinary
ONT `runid`/channel comments do not become invalid SAM fields with `-y`.
Realignment streams single-end tagged FASTQ instead
of reusing potentially untagged paired FASTQs. With `--keep-fastq` it first
writes them, tags included, to `<input stem>.fastq.gz` and aligns from that.
GPU ONT alignment is refused rather than silently losing modification data.
Single-end PacBio input takes the same path (see the README's alignment notes).

For CRAM realignment, `--input-ref` supplies the original decoding FASTA for
both platform detection and extraction; `--ref` selects the alignment target.
Without `--input-ref`, a CRAM lacking platform read groups is decoded with
`--ref` when its sequence names, lengths and MD5 checksums match the CRAM's
(realigning to the build it was encoded with), and otherwise with the reference-library FASTA whose
signature matches, **before** its read names are probed. A failed CRAM read-name probe
is an error, never a silent fallback to paired short-read extraction.
The usual realignment disk-space preflight also applies to streamed ONT reads.

### Experimental CPU backend: bonefish

Pass `--aligner bonefish` to `reads align` or `reads realign` for ONT DNA or PacBio HiFi.
The default aligner selection is unchanged. For example:

```sh
wgsextract reads align --r1 reads.fastq.gz --platform ont --aligner bonefish --ref hs38.fa
wgsextract reads realign --input reads.cram --platform hifi --aligner bonefish \
  --input-ref original.fa --ref hs38.fa --format CRAM
```

Install [bonefish 0.5.2 or later](https://github.com/DylanCosto/bonefish/releases/tag/v0.5.2)
and put `bonefish` on `PATH` with samtools 1.13 or later. WGSE checks the
versions and does not download them. The upstream release has Linux
x86-64/arm64 (glibc 2.28+) and Apple Silicon binaries. On Windows use the
Linux CLI inside WSL, or use minimap2 natively. The Bioconda 0.5.0 build
predates the modification-tag fix and is not supported.

WGSE selects bonefish's `dna` for ONT (`--preset map-ont`) and `hifi` for
HiFi (`--preset map-hifi` or `ccs`). The DNA scoring is closer to minimap2's
`lr:hq` than to `map-ont`, so mapped locations and MAPQ can differ. CLR,
RNA, short reads and `--gpu` are not supported with this backend. WGSE
streams the same tagged, primary reads as its minimap2 path and uses samtools
to produce a sorted and indexed BAM or CRAM, including the lossless CRAM
profiles. Bonefish runs in one pass (`--chunk-size` does not apply); a failed
mapping step restarts from the beginning. See [hardware](hardware.md#experimental-bonefish)
before using it on a whole genome.

### Lossless output profiles

`reads align` and `reads realign` accept `--output-profile default|archive|calling|fast`.
The default leaves `--format` and the installed encoder's defaults unchanged.
The other profiles select CRAM when `--format` is omitted. An explicit
profile conflicts with `--format BAM` and is refused; use
`--output-profile default` for BAM. When the profile comes from config.toml
instead, explicit `--format BAM` wins and the effective profile is default
(logged at info level), including in the desktop app and Python API:

| Profile | Encoding | Readers |
| --- | --- | --- |
| `archive` | CRAM 3.1, samtools' archive compression | Modern htslib and GATK 4.7+ |
| `calling` | CRAM 3.0, normal compression | GATK and older htslib-based callers, including DeepVariant |
| `fast` | CRAM 3.1, samtools' fast compression; larger files | Modern htslib and GATK 4.7+ |

All are lossless: full supplementary SEQ/QUAL, soft clipping and MM/ML/MN
tags are retained. Archive trades encoding time for smaller files; savings
depend on the reads. Fast makes the opposite trade-off: the measured
[Linux post-alignment slice](resource_estimates.md#fast-profile-on-a-linux-hg002-slice)
was 7.3% faster and 21% larger. This is separate from the aligner's `--fast`
preset, which can change alignments. Calling avoids DeepVariant's CRAM 3.1 compatibility
copy, not every caller's other staging requirements. Native pbmm2 only
writes BAM: auto selects minimap2 for PacBio CRAM profiles, while explicit
`--aligner pbmm2` is refused with a profile-specific message.
GPU alignment writes BAM first and converts it with samtools for these
profiles, so it needs temporary space for that BAM too.

On one 5M-pair HG002 short-read observation, archive reduced size by **9.4%**,
but writing was **1.9× slower**, SNP calling took **12% longer**, and peak
RSS during writing/calling was **2.71 vs 1.53 GB (about 1.8×)** compared
with default CRAM 3.1. These are single warm-cache observations on a shared
M1 Pro, not established performance guarantees; the trade-off depends on
the reads and reader.

The follow-up public **30× full HG002 genome** observation on Linux saved
**9.37%** with archive, but encoding/indexing took **3.10×** as long, used
**5.19 vs 1.38 GB encoder RSS**, and SNP calling took **1.63×** as long.
Calling output was **11.99% larger** than default. Retained ONT slices from
the realignment disk-growth investigation saved **3.56–6.53%** with archive;
the realigned slice's sequences, qualities and MM/ML/MN tags were unchanged.
Every profile gave identical SNP records within each dataset, including
**4,504,821 full-genome records**, read directly without conversion.
These are single shared-host measurements, not ONT caller-accuracy validation
or a full ONT-genome benchmark. See the [size/time tables and methodology](
resource_estimates.md#lossless-output-profile-measurements).

```bash
wgsextract reads realign --input ont.cram --ref hs38.fa --output-profile archive
wgsextract reads align --r1 reads_R1.fastq.gz --r2 reads_R2.fastq.gz \
  --ref hs38.fa --output-profile calling
```

Set `output_profile = "calling"` (or `"archive"` or `"fast"`) in `config.toml` for a
persistent default; `--output-profile default` overrides it. The typed API
and server expose the same `output_profile` option. The result manifest
records the effective profile in `metrics.output_profile`. Changing the
profile invalidates realign's completed alignment and chunk resume state.
Installed samtools is checked for the requested options and version before
mapping; WGS Extract does not install it.

`info`, extraction and bcftools calling read all profiles. Older
DeepVariant/Clair3 builds use the existing temporary compatible copy for
CRAM 3.1 output. Non-native `call small --caller deepvariant` stages CRAM 3.1 as CRAM 3.0 by
default. Its experimental `--direct-cram31` flag skips that copy and uses the
original indexed CRAM. Use it only with a caller build whose own decoder you
have verified, including any auxiliary tags your input needs. A successful
decode with host samtools does not verify DeepVariant's embedded decoder.
The default x86-64 DeepVariant 1.10.0 and `gh1100-ultima` images have dropped
`tp:B` tags on a valid CRAM 3.1 regression fixture.
The flag is not for Parabricks or `wgse-deepvariant` (which already reads
CRAM 3.1 directly). Rerun without the flag to restore staging.

GATK 4.7 and newer read CRAM 3.1 directly; whole-file
calling with an identified older GATK is refused before making a .dict. Use
calling output, convert to BAM (`reads convert --to bam`), or specify `call small --caller gatk
--region` for the existing regional BAM conversion.

### Chunked realignment

A whole-genome ONT realignment runs for days. In one pass, its sort spills
grow to more than the output (about 260 GB of temporary files for a 104 GB
51x CRAM, beside a 170 GB output), and a run killed near the end starts
over. So `reads realign` aligns long reads (ONT and PacBio, with minimap2) from a
coordinate-sorted, indexed BAM or CRAM in chunks of about `--chunk-size` of
the input (default `4G`; `0` aligns in one pass):

- Each chunk's primary reads (those starting in its regions, planned from the
  `.crai` or the BAM's `.bai`) are aligned and sorted on their own, then split
  into about 24 groups of the output's contigs. Unplaced unmapped reads form
  a chunk and a group of their own. The command uses a verified saved minimap2 index
  when available. Otherwise it builds one private index beside the output.
- When every chunk is done, each group is sorted across the chunks and
  appended to the output, and its pieces are deleted.
- Work lives in `<output>.chunks/`, and `state.json` there records each
  finished chunk and appended group. An interrupted or cancelled run
  resumes at its first unfinished chunk or group. Adding or removing a saved
  index does not invalidate completed work. Provenance lists the index form
  for each chunk in order (`minimap2_chunk_indexes`). Installing a native build does not switch an
  interrupted run away from upstream minimap2. If the input, reference,
  minimap2 or samtools version, or settings no longer match, or a one-pass
  run would replace completed chunks, WGS Extract stops and keeps the work,
  including an assembled file awaiting indexing. Restore the original input,
  reference, tool versions and settings to resume. To discard that work,
  use `--force-step align` to restart alignment, or `--no-resume` or
  `--force` to restart the whole run.
- The records are the same as a single pass's, in the same order. Only the
  header differs: minimap2's `@PG` names the index, and there is no
  `samtools sort` `@PG`.

**Before updating from v0.17.2:** finish interrupted chunked runs in that
version first. Its version 3 chunk files cannot be resumed with the newer
version 4 format, which uses BAM for intermediate groups. WGS Extract stops and reports how many
chunks and groups it would redo. Use `--force` or `--no-resume` only if you
want to discard that work. Completed `reads realign` journals
from v0.17.2 still work. Version 4 chunks can resume with or without a saved
minimap2 index. If a development build from before this check stopped after assembling the whole
BAM or CRAM, a newer version leaves that file unchanged and asks for a restart:
the saved progress holds only its size, which cannot prove what the file contains.

Temporary space is then about the largest chunk's sort spills, or the
largest group's. The output directory needs the output, plus a private index
(about 7.5 GB for hs38) when no saved index is used, plus the largest group while
assembling. The preflight checks this, sized from the index, and counts what
an interrupted run already wrote as done.
These still align in one pass:

- input smaller than one chunk;
- unsorted or unindexed input (such as basecaller uBAMs), or a CRAM whose
  `.crai` lists slices out of order;
- `--keep-fastq`;
- the `sr` preset, whose duplicates are marked across the whole alignment.

### Realigning from a URL

`--input` may be an `http://` or `https://` URL of an ONT or PacBio BAM or
CRAM, such as GIAB's HG002 CRAM:

```bash
wgsextract reads realign \
  --input https://ont-open-data.s3.amazonaws.com/giab_2023.05/analysis/hg002/sup/PAO83395.pass.cram \
  --ref hs38.fa.gz --outdir hg002
```

- htslib reads the input by byte range: no local copy is made, so the disk
  needs room for the output only.
- Its index (`URL.crai`, `.bai` or `.csi`) is downloaded beside the output
  and deleted once the alignment is done. Nothing is written to the current
  folder.
- The output goes to the current folder unless `--outdir` says otherwise.
- Chunks and resuming work as for a local file. The step journal recognises
  the input by the server's `ETag` or `Last-Modified`, so a rerun skips an
  completed alignment for an unchanged input. If the server sends neither
  header, WGS Extract cannot verify that the input is unchanged. It cannot
  resume completed chunks and stops rather than discarding them. Use
  `--force-step align` to start the alignment over. Without completed chunks
  to protect, a rerun starts over automatically.
- A dropped connection fails the chunk it was in. If the input can be
  verified, rerun to resume there.
  Failing to download the index stops the run too. Only a missing index
  (404, or S3's 403) makes the run align in one pass.
- The URL must be public: one with a query string or credentials (a signed
  URL) is refused, so no token reaches the manifest, the journal or a log.
- samtools must read http(s): its htslib needs libcurl, which the Windows
  build lacks.
- Short reads are refused: their realignment collates the input, which needs
  a local file. The local server (`wgsextract serve`) refuses URLs, which it
  would otherwise fetch on any caller's behalf.

## Combining flow-cell runs

A sample sequenced on several flow cells, each aligned to the same reference,
becomes one BAM or CRAM with `reads merge`:

```bash
wgsextract reads merge run1.bam run2.bam --sample HG002 --output HG002.bam
```

- **Read groups.** Each run keeps its own read group, so callers can tell the
  runs apart. If an input has no `@RG` lines or reads without an `RG` tag,
  or with `--attach-rg`, each input's read group is named after its file
  (`run1`, `run2`); each input must then hold at most one. Otherwise the inputs' read groups are kept, and
  IDs that clash get a suffix (warning `read_group_conflict`). Identical
  `@RG` lines in several inputs (`minimap2 -R '@RG\tID:HG002'` for every
  flow cell) are one read group only if they name the run (`PU`, or an ONT
  `DS` `runid=`) or templates span the files (one run split by region);
  otherwise each run keeps its own, suffixed ID (warning `read_group_renamed`).
- **Sample.** Every read group gets the same `SM`: `--sample`, else the
  inputs' own. Inputs naming different samples are refused unless `--sample`
  is given; inputs naming none take the output's name (`sample_name_assumed`).
- **Platform.** Missing `PL` fields are filled from the detected platform.
  Reads from different platforms (ONT and Illumina, say), in one input or
  across them, are refused.
- **Reference.** Inputs must share contig names and lengths, and MD5s where
  both headers list them.
- **Output.** The BAM or CRAM and its index are replaced together, and old
  indexes are removed. A destination that is the same file as an input or its
  index is refused, even if it has a different name through a link.
- **Duplicates.** The first 5,000 reads of each input are compared. A run
  included twice (the same reads, as sequenced, in two inputs, even if
  realigned) is refused, as are ONT runs sharing read IDs, which name
  molecules: a run basecalled twice. Other different reads that share names
  warn `read_name_collision`.
- **Modifications.** `MM`/`ML` tags pass through unchanged. If only some runs
  carry them, or their read groups name different modified-base models, the
  merge warns (`mod_tags_partial`, `mod_models_differ`).
- **Coverage.** For indexed inputs, each run's and the combined autosomal
  depth are printed and recorded in the result.

## Basecalling

`reads basecall` turns POD5 signal (a file, or a folder searched recursively) into an
unaligned BAM with ONT's [Dorado](https://github.com/nanoporetech/dorado), 1.0
or newer. Dorado is optional and is licensed under the **Oxford Nanopore
Technologies PLC. Public License Version 2.0** (the licence file of release
2.2.0), which allows use for research purposes only, with data from Oxford
Nanopore devices.

WGS Extract installs Dorado 2.2.0 once you accept that licence: the Tools
page's Install button asks first, or run
`wgsextract tools get dorado --accept-license`. Without
`--accept-license` the command shows the licence and downloads nothing. It
downloads ONT's official release for Linux x64 (about 3.5 GB) or ARM64
(1.8 GB; ONT's default CUDA 12 build), Apple silicon Macs (52 MB) or
Windows x64 (2.8 GB), checks its pinned SHA-256, and unpacks it into
`dorado` under the managed tools folder (`jar_directory`). The Linux and
Windows releases include CUDA libraries. `wgsextract tools remove dorado`
removes that release folder only. `tools needs` never accepts the licence for
you, so the app's Install and Continue leaves Dorado to the Tools page.

A Dorado you install yourself works too: put its `bin` folder on PATH, set
`dorado_executable` in config.toml, or pass `--dorado-path`. A missing or older
Dorado stops the command with that hint before anything runs. FAST5 input is
refused with the `pod5 convert fast5` command that converts it.

```bash
wgsextract reads basecall --input pod5/ --modified-bases 5mCG_5hmCG
wgsextract reads align --r1 pod5.hac.5mCG_5hmCG.bam --ref hs38.fa.gz
wgsextract methylation pileup --input pod5.hac.5mCG_5hmCG_aligned.bam --ref hs38.fa.gz
```

- **Models.** `--model` is `fast`, `hac` (the default) or `sup`, optionally
  pinned (`sup@v5.2.0`), or a downloaded model folder. Dorado picks the model
  for the run's chemistry from the POD5 and downloads it, and the modification
  models `--modified-bases` names (`5mCG_5hmCG`, `5mC_5hmC`, `6mA`, ...), into
  the models folder: `--models-dir`, else `dorado_models_directory` in
  config.toml, else `dorado-models` in the WGS Extract cache. Later runs reuse
  them. Uninstalling deletes [cached models no other install
  uses](installation.md), but nothing in a folder you chose.
- **Device.** `--device auto` (the default) uses the GPU of a Mac with Apple
  silicon (`metal`), else an NVIDIA GPU that `nvidia-smi -L` lists
  (`cuda:all`), else the CPU, which the run warns about
  (`basecall_on_cpu`). `--device cpu`, `metal`, `cuda:all` or `cuda:0,1`
  choose one.
- **Output.** `<POD5 file or folder stem>.<model>[.<modifications>].bam` beside
  the POD5 input, or in `--outdir`, so a `sup` re-basecall doesn't replace the
  `hac` BAM. It keeps Dorado's read group (`PL:ONT`, the models in `DS`) and
  read tags, `MM`/`ML` included, so `reads align --r1` detects ONT and carries the
  modifications into the aligned BAM. The manifest records the reads, device,
  Dorado version and models, and with `--modified-bases` how many reads got
  `MM`/`ML` tags; it warns (`no_modification_tags`) when none did, and
  (`no_reads`) when Dorado wrote no reads.
- **Subsets.** `--read-ids FILE` basecalls only the listed reads.
  `--regions-bed panel.bed --alignment sample_aligned.bam` re-basecalls the
  reads the alignment maps in those regions, for example with `--model sup`
  for a gene panel after a `hac` run. A read Dorado split is named by its
  parent (`pi` tag), the ID its signal has in the POD5; unmapped reads are
  left out. Both write `<stem>.<model>[.<modifications>].subset.bam`.

## Small variants

`call small --caller deepvariant` automatically selects `ONT_R104` for detected ONT input.
`--ont` is an alias for `--model-type ONT_R104`; explicit model selectors
override detection. Contradictory ONT selectors are rejected.

```sh
wgsextract call small --caller deepvariant -i hg002-ont.bam --ref chr20.fa \
  --region chr20:10000000-10010000 --threads 1 --outdir ont-variants
```

This model supports **R10.4.1 only**. R9.4.1/R9.4 data is unsupported; the CLI
warns when `@PG` or `@RG DS` basecaller metadata identifies it. UUID names
cannot identify chemistry, so absence of a warning does not establish support.
Use Google's installed `google/deepvariant:1.10.0` image (the default), or an
installed `run_deepvariant` that provides this model. Dependencies are checked,
never installed automatically.

`ONT_R104` requires x86-64. Linux ARM64 remains WGS-only, and ONT calling is
also refused on Apple Silicon rather than assuming emulation is qualified.
Other models retain their existing platform policy. The pinned Parabricks
4.8.0-1 supports `deepvariant --mode ont`, selected by `--gpu`; this command
mapping is tested, but GPU ONT accuracy has not been hardware-qualified here.
CPU container temporary files and HOME stay inside the owned output work
directory and are removed after the run.

### Clair3 (optional)

`call small --caller clair3` runs [Clair3](https://github.com/HKU-BAL/Clair3) 2.x, an
ONT-trained small-variant caller. It is optional, and DeepVariant remains the
default ONT caller. The CPU Pixi environment locks Clair3 2.0.6, which
Bioconda builds for **Linux x86-64, Linux ARM64 and Apple Silicon macOS**.
It is not available on Windows (use WSL2) or Intel Macs. Install it into its
own Pixi environment with `pixi install -e clair3`. The CLI checks for it but
never installs it.

Clair3 2.0.6 no longer counts reads clipped at a deletion breakpoint as
reference support ([Clair3 #493](https://github.com/HKU-BAL/Clair3/pull/493)).
That can change reported indel allele fractions compared with 2.0.5.

Clair3 2.0.5 and newer read CRAM 3.1 directly. Older Clair3
builds on `PATH` can't decode some CRAM 3.1 blocks (#604), so for them the
command calls from a temporary CRAM 3.0 copy.

Clair3 runs on the CPU by default. On **Apple Silicon**, `call small --caller clair3 --gpu`
selects MPS inference in the WGSE-built **code-only** `wgse-clair3` package.
It preserves the CPU streaming pipeline and high-depth scaling, including
gVCF; it does not select upstream's CUDA disk-tensor pipeline. Preflight
refuses missing/unpatched packages or unavailable PyTorch MPS, even with
`--no-preflight`, rather than falling back or installing anything. On Apple
Silicon, run `pixi install --locked -e clair3-mps` to install the pinned
Clair3 2.0.6 MPS package (`wgse-clair3` 0.2.0 build 1;
[release and pin](../native/clair3/README.md#packaging-and-release)).
It includes upstream's bounded gVCF likelihood cache. The
[cache qualification](../native/clair3/README.md#gvcf-likelihood-cache)
preserved every VCF and gVCF record with the cache enabled versus disabled.
Compared with the previous 2.0.5 build, it also includes upstream's
allele-count fix, so some DP, AD and AF values differ; it is not a cache-only
backport.
Models are resolved and checked the same way as on the CPU; the MPS package
redistributes **no weights** (ONT Rerio's licence is research-only).
This is the WGSE-patched build; [upstream MPS support](https://github.com/WGSExtract/wgsextract-cli/issues/985)
is tracked separately.

With Clair3 2.0.5 on an M1 Pro (10 cores, 32 GiB; four calling threads), the
original-alignment public HG002 chr20:10-11 Mb slice produced identical **1,830 sites, alleles,
GT and FILTER** on CPU/MPS, including gVCF calling. QUAL differed by at most
0.01; sample fields matched exactly. All **32,362 gVCF reference records**
matched in every column. Through the real CLI, CPU/MPS took **27.43/22.26 s**
without gVCF and **37.01/32.63 s** with it (2026-11-18). These shared-host,
startup-heavy slice timings are not whole-genome speed claims. This is not
the realigned slice behind the older Linux/M1 figures below.

On whole chr20 (64.44 Mb), paired four-thread gVCF calls also matched:
**142,070 sites/alleles/GT/FILTER** in both VCF and gVCF, and **3,084,277
reference records identical in every column**. QUAL differed by at most
0.03; six PL fields and two GQ fields differed by one, without changing GT
or FILTER. In an awake paired repeat (2026-11-19, `caffeinate`, shared bench
lock), CPU took **20.36 min** and MPS **15.19 min**: about **1.34x** end to
end, with the same results. See the [sizing table and caveats](resource_estimates.md#clair3-on-the-gpu).

On the same M1 Pro, [paired whole-primary-genome runs](https://github.com/WGSExtract/wgsextract-cli/issues/1101#issuecomment-7264733347)
used native Clair3's opt-in LongPhase intermediate phasing and gVCF. They
called chr1–22, chrX, chrY and chrM separately. CPU took **11 h 27 min** and
MPS **8 h 21 min** for calling, excluding staging. See the
[resource measurements](resource_estimates.md#clair3-on-the-gpu).
RTG `vcfeval` gave identical scores for CPU and MPS autosomal PASS calls
against HG002 GRCh38 GIAB v4.2.1 with no QUAL tuning:

| GIAB evaluation region | SNV precision / recall / F1 | Indel precision / recall / F1 |
| --- | --- | --- |
| Confident | 0.9978 / 0.9951 / 0.9964 | 0.9043 / 0.8345 / 0.8680 |
| Confident ∩ v3.5 all-difficult | 0.9887 / 0.9886 / 0.9886 | 0.8591 / 0.7656 / 0.8097 |

The paired whole-genome outputs were not identical: two VCF variant keys
(CHROM/POS/REF/ALT/FILTER/GT) appeared only in CPU and one only in MPS.
Some records with matching keys had different QUAL or annotations.
MPS emitted one extra gVCF reference record; the other reference records
matched in every column.

#### Clair3 2.0.6 MPS qualification

On Apple Silicon, paired CPU and MPS runs on public HG002 chr20:10–11 Mb
used the same Clair3 2.0.6 native library and `r1041_e82_400bps_sup_v410`
weights. All 1,819 VCF and 34,206 gVCF record keys matched. GT, FILTER,
AF, AD, DP, PL and INFO matched, including the five previously recorded
AF corrections. Ten sites differed in QUAL (maximum 0.97) and two in GQ
(maximum 1). The same sites differed in both VCF and gVCF.

| chr20 position (1-based) | REF>ALT | CPU / MPS QUAL | CPU / MPS GQ |
|---:|:---:|---:|---:|
| 10,005,695 | A>G | 30.45 / 30.44 | 30 / 30 |
| 10,096,627 | A>G | 72.25 / 73.22 | 72 / 73 |
| 10,117,874 | A>G | 31.23 / 31.22 | 31 / 31 |
| 10,121,600 | T>C | 30.56 / 30.57 | 30 / 30 |
| 10,391,809 | T>C | 26.98 / 26.99 | 26 / 26 |
| 10,449,208 | T>G | 30.19 / 30.18 | 30 / 30 |
| 10,476,141 | A>G | 70.79 / 71.45 | 70 / 71 |
| 10,498,221 | A>G | 32.58 / 32.59 | 32 / 32 |
| 10,520,625 | T>G | 29.34 / 29.33 | 29 / 29 |
| 10,633,647 | A>G | 26.85 / 26.86 | 26 / 26 |

At the two sites with GQ changes, the full-alignment model's selected
float32 probability was two representable steps higher on MPS. At
10,096,627 the probabilities were 0.9999994039535522 and
0.9999995231628418; at 10,476,141 they were 0.9999991655349731 and
0.9999992847442627. Substituting those probabilities into Clair3's
`10 - 10 log10((1 - p + 1e-10) / (p + 1e-10))` score reproduced both
QUAL differences. The score amplifies small probability differences near
one. This check does not identify which inference operation contributed
the difference or establish a bound for other samples.

On **x86-64 Linux**, `call small --caller clair3 --gpu` runs its neural networks on an NVIDIA
GPU from HKU's CUDA image of Clair3
2.0.6, pinned by digest (`docker pull
hkubal/clair3:v2.0.6_gpu@sha256:d4aaf4462836d3a2a63e671b0a60a5dd7d8fc2bd20ff4a6acf647b0a2fa2f069`,
about 5.7 GB to download; `clair3_gpu_image` in `config.toml` for another build). It needs
x86-64 Linux (or WSL2), the NVIDIA driver, Docker and the NVIDIA Container
Toolkit; the CLI checks for them and the image but installs nothing. Clair3
starts a GPU worker only on a GPU with 7.8 GiB free, so the command gives it
only such GPUs and refuses to start when none has; each worker used 1.0-1.3
GB of GPU memory here. It also refuses an image whose PyTorch can't use the
GPU, where Clair3 would quietly call on the CPU, and holds the container to
`--threads` CPUs. A custom image's Clair3 version is read from the image,
not its tag, to decide whether CRAM 3.1 reads need a CRAM 3.0 copy. The
model still comes from `--model`, `clair3_model` or the reads' metadata, as
on the CPU, and is checked the same way; a bundled model name needs the
`clair3` Pixi environment, otherwise pass the model's directory.

The CUDA GPU mode needs far more disk than CPU or MPS: in the Clair3 2.0.5
benchmarks below, it wrote every full-alignment tensor into its work folder before the
GPU predicts any, about 100 GiB for a 43x whole genome and two to four times
that for 6-15x reads, which send it more low-quality candidates. Clair3 has
no option to stream or batch them. `call small --caller clair3` samples the reads' depth,
estimates this peak for the bases it calls and refuses to start when the
output directory's disk lacks it (`--no-preflight` overrides; see
[Clair3's temporary space](resource_estimates.md#clair3s-temporary-space)).
Choose an `--outdir` on a disk with room, or call a whole genome in
`--region` batches (for example a few chromosomes at a time).

On the HG002 chr20:10-11 Mb slice below, `--gpu` gave the same 1,829 calls
as the CPU (alleles, genotypes and filters; QUAL within 0.19, GQ within 1).
On all of chr20 it took 8.5 min instead of 10.3 min on 4 CPUs
([resource estimates](resource_estimates.md#clair3-on-the-gpu)), with
the same vcfeval F1 (0.9785), but about 2,700 of the 144,543 records (1.8%)
were missing, extra or genotyped differently. About two thirds lie in the
25.5-32 Mb pericentromere, where depths pass 216x: Clair3 2.0.5's GPU mode
stores pileup counts as 8-bit integers, so counts above 127 wrap, and skips
the CPU mode's scaling of such deep pileups; every pileup call whose quality
changed by 1 or more was deeper than 100x. With both fixed by hand, the
pileup calls matched the CPU's (QUAL within 0.03), but 6 of 360,471 flipped
near a threshold, which changes WhatsHap's phasing and so about 1,000
full-alignment calls, with the same F1.

Bioconda's unpatched caller cannot select Apple MPS. Its Linux Clair3
depends on CPU-only PyTorch (`pytorch-cpu`), so its `--use_gpu` falls back to
the CPU. With conda-forge's CUDA PyTorch swapped in by hand,
Bioconda's own Clair3 ran on the GPU and gave the same calls (#639).

On the HG002 chr20:10-11 Mb slice (R10.4.1 sup v4.0.0 reads, model
`r1041_e82_400bps_sup_v400`, 4 threads), Clair3 2.0.5 on Linux x86-64 gave
the same records as 2.0.3, from CRAM 3.1, CRAM 3.0 and BAM input (vcfeval F1
0.979 against GIAB v4.2.1). On an Apple M1 it took 44 s, and 1,786 of its
1,827 calls matched the 1,829 Linux calls in alleles and genotype. The rest
were mostly multi-allelic homopolymer indels, and qualities differ slightly,
because floating-point results can differ between CPU backends. Its F1 was
0.978.

On Linux ARM64 (Ubuntu 24.04, Ampere Altra, Azure `Standard_D4ps_v5`,
4 cores, 16 GiB RAM), the native `clair3` Pixi environment installed
successfully. The same realigned 1 Mb slice, supplied as CRAM 3.1 with the
full hs38 reference, took **95.77 s wall and 0.52 GiB peak RSS** through the
CLI with 4 threads (2026-11-15). All **1,829 sites, alleles, genotypes and
FILTER values matched Linux x86-64**; only two QUAL values differed, by
0.01. Both used Clair3 2.0.5 and CPU PyTorch 2.14.1.

```sh
wgsextract call small --caller clair3 -i hg002-ont.bam --ref chr20.fa \
  --region chr20:10000000-11000000 --threads 2 --outdir ont-clair3 \
  --model r1041_e82_400bps_sup_v500
```

The model must match the basecaller that produced the reads. It is chosen in
this order:

1. `--model NAME|DIR`;
2. `clair3_model` in `config.toml`, for example
   `clair3_model = "/data/clair3-models/r1041_e82_400bps_sup_v420"`;
3. the Dorado/Guppy basecaller model named in the `@RG` (`DS:basecall_model=`,
   ID) or `@PG` header lines. For example, `dna_r10.4.1_e8.2_400bps_sup@v5.0.0`
   selects `r1041_e82_400bps_sup_v500`, R10.4 E8.1 selects `r104_e81_*_g5015`,
   and R9.4.1 selects `r941_prom_sup_g5014`.

If the header names no basecaller (common after realignment, or for older
public data), or names several, the command stops and asks for `--model`. A
model for another pore, kit or speed than the metadata states is refused. A
different accuracy (hac/sup) or basecaller version is allowed with a warning.
HiFi and Illumina models are refused, as are `*_with_mv` models, which need
Dorado move tables and `--enable_dwell_time`.

A `NAME` is one of the models Bioconda bundles in the selected environment
(`.pixi/envs/clair3/bin/models` for CPU and NVIDIA, or
`.pixi/envs/clair3-mps/bin/models` for MPS; the error lists them). Download others
(for example Dorado v4.2/v4.3 models) from HKU's PyTorch catalogs, keeping
the directory name:

```sh
m=r1041_e82_400bps_sup_v420
mkdir -p clair3-models/$m
for f in pileup.pt full_alignment.pt; do
  curl -fL -o clair3-models/$m/$f \
    https://www.bio8.cs.hku.hk/clair3/clair3_models_rerio_pytorch/$m/$f
done
```

Then set `clair3_model` in `config.toml` to that directory, or pass it with
`--model`.

Bundled models are in `clair3_models_pytorch/`, Rerio-derived models in
`clair3_models_rerio_pytorch/`. Clair3 1.x TensorFlow models do not work with
Clair3 2.x. Before calling, the CLI checks both files against the SHA-256
digests pinned in `src/wgsextract_cli/assets/clair3/models.json`, which
covers 31 ONT models from both catalogs. A mismatch is an error. A model
without a pin, such as a custom one, runs with a warning.

#### Clair3 split inference

The experimental ONNX commands support only Clair3 2.0.5's ONT
`r1041_e82_400bps_sup_v400` checkpoints. Get the two `.pt` files from HKU
using the explicit download above, substituting `v400` for `v420` in the
model name. The model is subject to the research-only ONT Public License
1.0. WGS Extract does not distribute the checkpoint or its ONNX export.

On Linux x64, install the optional environment, then export the local files:

```sh
pixi install --locked -e onnx
wgsextract tools model clair3-onnx --stage pileup \
  --checkpoint clair3-models/r1041_e82_400bps_sup_v400/pileup.pt \
  --output pileup.onnx
wgsextract tools model clair3-onnx --stage full_alignment \
  --checkpoint clair3-models/r1041_e82_400bps_sup_v400/full_alignment.pt \
  --output full_alignment.onnx
```

The exporter checks the SHA-256 of both the input checkpoint and the generated
graph. It runs offline and leaves the previous output intact if a checksum
doesn't match.

On native Windows x64 or Linux x64, install `onnx` explicitly and score an
array saved by a Clair3 feature pipeline:

```text
wgsextract call clair3-onnx --stage pileup --model pileup.onnx --tensors pileup.npy --output pileup.prediction
```

The input is an uncompressed NumPy `.npy` array from the model's inference
boundary: pileup is `int32` `(N, 33, 18)` after Clair3's high-depth scaling;
full alignment is `int8` `(N, 89, 33, 8)` without move-table features. Keep
the candidate positions and alternate allele information in the same row
order on the machine that created the tensors; neither is in the array.
The output is a NumPy `float32` array with one row per candidate (24
columns for pileup, 90 for full alignment), not a VCF.

This is a stage for pipelines that already produce these tensors. It does
not add a BAM-to-tensor command, decode VCF records, or phase variants on
Windows. For a complete native Clair3 run, use Linux; on Windows, use WSL
or Docker. No GPU execution provider is supported by this stage.

#### Clair3 accuracy on public HG002

On a 1 Mb slice (chr20:10-11 Mb) of public HG002 R10.4.1 sup reads (ONT's
GIAB 2023.05 release, which records `basecaller_cfg
dna_r10.4.1_e8.2_400bps_sup@v4.0.0`), realigned with `reads realign` and scored with
`rtg vcfeval` against GIAB v4.2.1 inside its confident regions (1,355 SNVs and
234 indels):

| Caller | SNV F1 | Indel F1 | Overall F1 |
| --- | --- | --- | --- |
| `call small --caller deepvariant` (`ONT_R104`) | 0.999 | 0.875 | 0.982 |
| `call small --caller clair3 --model r1041_e82_400bps_sup_v400` (matching model) | 0.997 | 0.862 | 0.979 |
| `call small --caller clair3 --model r1041_e82_400bps_sup_v410` (bundled) | 0.998 | 0.891 | 0.984 |
| `call small --caller clair3 --model r1041_e82_400bps_sup_v420` | 0.998 | 0.839 | 0.977 |

The callers are within a few indels of each other on this slice, so
DeepVariant stays the default. Results on all of chr20 are under
[Validation on GIAB HG002](#validation-on-giab-hg002).

#### Clair3 intermediate phasing

`call small --caller clair3` keeps WhatsHap for the intermediate phasing that feeds
full-alignment calling. To try LongPhase, pass
`--use_longphase_for_intermediate_phasing=True` to the **native Clair3
launcher**, not to `wgsextract call small --caller clair3`. Native invocations
bypass WGS Extract's preflight. On Linux ARM64, first run
`pixi install --locked -e clair3` to update an existing environment to the repaired
LongPhase build. An old environment can still contain `h02b7777_0`, which hangs
while parsing options ([#3206, Clair3 on Linux
ARM64](https://github.com/WGSExtract/wgsextract-cli/issues/3206)). WhatsHap remains
the default; LongPhase is opt-in.

On Apple Silicon, the native `wgse-clair3` launcher also accepts
`--device=mps --use_gpu=False` to keep the streaming pipeline.
This setting is separate from the phaser selection in [`call phase`](#phasing).

In the [paired HG002 ONT run](https://github.com/WGSExtract/wgsextract-cli/issues/1124#issuecomment-7175184658)
on the M1 Pro (Clair3 2.0.5, four threads, gVCF), switching from WhatsHap
to LongPhase cut the chr20 phasing job from **190.88 to 21.00 s** on CPU.
For the full chr20–22 call, elapsed time dropped from **38.09 to 35.34 min**
on CPU and **29.49 to 24.23 min** on MPS. Chr20 PASS-call scores were the
same on CPU and MPS for each phaser (RTG `vcfeval`, HG002 GRCh38 GIAB v4.2.1):

| GIAB evaluation region | Phaser | SNV precision / recall / F1 | Indel precision / recall / F1 |
| --- | --- | --- | --- |
| Confident | WhatsHap | 0.9984 / 0.9963 / 0.9973 | 0.8908 / 0.8175 / 0.8526 |
| Confident | LongPhase | 0.9986 / 0.9965 / 0.9975 | 0.8894 / 0.8176 / 0.8520 |
| Confident ∩ v3.5 all-difficult | WhatsHap | 0.9899 / 0.9894 / 0.9896 | 0.8381 / 0.7408 / 0.7865 |
| Confident ∩ v3.5 all-difficult | LongPhase | 0.9913 / 0.9899 / 0.9906 | 0.8362 / 0.7408 / 0.7856 |

Across chr20–22, gVCF reference records changed with the phaser:
**6,845,106** with WhatsHap vs **6,848,537** with LongPhase.

A [Linux CPU repeat on chr20 alone](https://github.com/WGSExtract/wgsextract-cli/issues/1124#issuecomment-7216944181)
used the same HG002 ONT release and model, four threads and gVCF. WhatsHap
and LongPhase took **31.52 and 24.87 min** end to end; the phase jobs took
**200.18 and 21.64 s**. Pileup was also slower in the WhatsHap arm, before
the phaser ran, so the full wall-time difference is not a controlled
estimate of the phaser's effect.

| GIAB evaluation region | Phaser | SNV precision / recall / F1 | Indel precision / recall / F1 |
| --- | --- | --- | --- |
| Confident | WhatsHap | 0.9985 / 0.9965 / 0.9975 | 0.8931 / 0.8167 / 0.8532 |
| Confident | LongPhase | 0.9987 / 0.9968 / 0.9978 | 0.8907 / 0.8158 / 0.8516 |
| Confident ∩ v3.6 all-difficult | WhatsHap | 0.9901 / 0.9893 / 0.9897 | 0.8413 / 0.7397 / 0.7872 |
| Confident ∩ v3.6 all-difficult | LongPhase | 0.9917 / 0.9903 / 0.9910 | 0.8377 / 0.7383 / 0.7849 |

The chr20 gVCF had **3,081,383** WhatsHap reference records and **3,085,105**
LongPhase reference records, of which **3,078,909** matched in every column.
The lower indel F1 with LongPhase has not been shown to fall within run-to-run
variation. These ONT results do not establish a whole-genome saving or
qualify a PacBio default.

A Linux ARM64 repeat with Clair3 2.0.6 and repaired LongPhase build 4 used
HG002 ONT R10.4.1 whole chr20, the matching v400 model and four threads on one
4 KiB-page machine.
WhatsHap and LongPhase took **606 and 494 s** end to end; the intermediate
phasing jobs took **132 and 18 s**. Peak memory **including file cache** was
**5.77 and 7.00 GB** (+21.3%); sampled process memory was **3.48 and 3.85 GB**
(+10.6%). There was only one run per phaser, not in alternating order, so these
figures do not establish a speed or memory difference caused by the phaser.
Sampling can miss short process-memory peaks.

Scores below use **exact-allele matching with bcftools** in the GIAB v4.2.1
confident regions, not RTG `vcfeval`; they are **not comparable with the RTG
tables above**.

| Phaser | SNV precision / recall / F1 | Indel precision / recall / F1 |
| --- | --- | --- |
| WhatsHap | 0.9986 / 0.9968 / 0.9977 | 0.9135 / 0.8285 / 0.8689 |
| LongPhase | 0.9987 / 0.9971 / 0.9979 | 0.9110 / 0.8268 / 0.8669 |

LongPhase produced 3,722 more gVCF reference records. The lower indel F1 has not
been tested against run-to-run variation. These results do not qualify a
whole-genome or PacBio default, or 16 or 64 KiB-page Linux ARM64 kernels.

## Structural variants

`call sv` runs Sniffles2 for detected ONT input; `--ont` requests the same
explicitly, and the platform-neutral `--long-read` selects Sniffles for any
long-read data. pbsv is PacBio-only, so it is refused for ONT (detected or
`--ont`), whether chosen by `--caller pbsv` or by `--pacbio`'s pbsv default. `--ont`/`--long-read` with `--caller delly`, and `--ont`
with `--pacbio`, are rejected; an explicit `--caller delly` on detected ONT or
PacBio reads runs but warns (a `short_read_sv_caller` manifest warning) that
Delly is a short-read caller.

PacBio input gets a long-read caller too, whether detected (read group
`PL:PACBIO`) or declared with `--pacbio`: pbsv when installed, else Sniffles.
HiFi reads get pbsv's CCS thresholds; detected subreads (CLR, every read group's
`DS` naming `READTYPE=SUBREAD`) keep its defaults, as does an explicit
`--caller pbsv` unless `--ccs` is added. When neither pbsv nor
Sniffles is installed, `call sv` stops and names the `pacbio` Pixi environment,
which provides Sniffles, and pbsv on Linux x64 only, rather than silently
falling back to Delly; it never installs them. Pass `--caller delly` to use Delly anyway. The result manifest's
`caller` metric names the tool and `caller_reason` says why it was chosen (for
example `detected PacBio HiFi reads`, `--pacbio`, or `--caller`).

```sh
wgsextract call sv -i hg002-ont.bam --ref chr20.fa \
  --region chr20:10000000-11000000 --threads 1 --outdir ont-svs
```

Sniffles2 runs with its defaults, which are tuned for both ONT and HiFi.
`--tandem-repeats BED` is forwarded to Sniffles (as well as pbsv). On HG002
chr20, though, Sniffles' own GRCh38 TRF annotation *lowered* agreement with the
GIAB v5.0q benchmark (F1 0.861 without it, 0.797 with it; see
[validation](#validation-on-giab-hg002)), so it is not passed by default.
Mosaic mode (`--mosaic`) is not used: this command calls germline SVs. The VCF
sample is the reads' `@RG SM` when they name one sample (Sniffles itself would
write `SAMPLE`).

Without `--region`, Sniffles skips contigs shorter than 1 Mb (chrM, unplaced and
decoy contigs), so they get no SV calls. A `--region` on such a contig is
called. Install Sniffles (for example via the `pacbio` Pixi environment); it is
checked, not installed automatically.

## Methylation

`methylation pileup` turns the MM/ML base-modification tags that Dorado writes
(with a modified-base model such as `5mCG_5hmCG`) into a bedMethyl table with
ONT's [modkit](https://github.com/nanoporetech/modkit) `pileup`. modkit is
optional. Install it with `pixi install -e modkit`; the CLI checks for it but
never installs it. Bioconda builds modkit for Linux and macOS only, so the
command is refused on native Windows; use WSL2 there.

```sh
wgsextract methylation pileup -i hg002-ont.bam --ref chr20.fa \
  --region chr20:10000000-11000000 --threads 2 --outdir ont-methylation
```

It writes `<input>.cpg.bedmethyl.gz` (BGZF, tabix-indexed) and
`<input>.cpg.methylation.tsv`, and logs the summary. With `--format parquet`
(needs the optional `pyarrow`) the summary is `<input>.cpg.methylation.parquet`
and every site is also saved, typed, in `<input>.cpg.bedmethyl.parquet`; see
[Parquet output](parquet.md). Per modification, the
summary lists sites, sites with at least 5 valid calls, median coverage, the
weighted fraction modified (all calls pooled), the mean per-site level, and the
shares of sites at 80% or more and at 20% or less.

| Setting | CLI | `config.toml` | Default |
| --- | --- | --- | --- |
| Context | `--context cpg\|all` | `methylation_context` | `cpg` |
| 5hmC as well as 5mC | `--5hmc` / `--no-5hmc` | `methylation_5hmc` | off |
| Sum both strands of each CpG | `--combine-strands` / `--no-combine-strands` | `methylation_combine_strands` | on |

`--region` takes 1-based, inclusive regions (several separated by commas), and
`--threads` sets modkit's threads. Strands can only be summed at palindromic
motifs, so `--context all` turns combining off, and asking for both is an error.

Before modkit runs, the CLI samples 200 primary reads. If none carries MM/ML
tags it stops and explains why: the basecaller had no modified-base model, or
the reads were realigned through FASTQ without keeping the tags. `wgsextract
reads realign` keeps them. A partly tagged input only warns. Short-read input
(Illumina, Ultima, DNBSEQ) is refused, because bisulfite and EM-seq data need a
conversion-aware aligner. Input whose platform cannot be told runs with a
warning, as long as it carries the tags.

modkit 0.6 skips every read whose MM tag has an opposite-strand entry (such as
`G-h?` or `T-a.`), so the CLI counts them while sampling. When every tagged read
has one, it refuses with the cause. Otherwise it warns that coverage comes from
the remaining reads. For Nanopore these are Dorado duplex reads (`dx:i:1`):
use the simplex reads. PacBio HiFi 5mC with only `C+m?` entries, from primrose or
ccs-kinetics, is accepted. Current Jasmine also calls 5hmC (`C+h?`/`G-h?`) and
6mA (`A+a.`/`T-a.`) by default, so its reads are refused until Jasmine is re-run
with only its 5mC model. For the same reason, `--5hmc` warns on PacBio input.

On the same HG002 R10.4.1 chr20:10-11 Mb slice (ONT open data `PAO83395`,
about 54x; 8,108 strand-combined CpGs with at least 5 calls):

| Check | Result |
| --- | --- |
| All CpGs | 66.7% methylated |
| CpGs outside CpG islands and promoters | 72.6% |
| CpGs in the slice's 5 UCSC CpG islands | 1.4% (each island 0.1-8.5%) |
| CpGs within 1 kb of RefSeq TSSs | 14.2% |
| 5hmC (`--5hmc`) | 1.0% |
| Per-site agreement with ONT's published HG002 60x CpG calls | Pearson 0.98, Spearman 0.94, median difference 2.9 points |

The same reads realigned with `wgsextract reads realign` gave the same result, so the
tags survive realignment.

Platform detection, tagged CPU alignment/realignment, x86-64 DeepVariant
ONT_R104 calling, optional Clair3 calling (Linux and Apple Silicon), Sniffles SV calling,
optional modkit CpG methylation and optional read-backed phasing are supported.

### Promoter, CpG island and imprinted DMR summaries

Use `methylation regions` on a coordinate-sorted, strand-combined CpG
bedMethyl from `methylation pileup`, or on a precomputed modkit-style
bedMethyl with valid-call and modified-call counts. It also reads the typed
`.bedmethyl.parquet` from pileup. You don't need modkit to summarize these
files; the command works natively on Windows with `samtools`. Supply the
indexed plain or BGZF FASTA used for the pileup and declare its assembly
(`hg38` or `t2t`, the CHM13v2.0/hs1 build).

```bash
wgsextract methylation regions -i sample.cpg.bedmethyl.gz --ref hg38.fa \
  --build hg38 --preset promoters --outdir reports
wgsextract methylation regions -i sample.cpg.bedmethyl.gz --ref hg38.fa \
  --build hg38 --preset cpg-islands --outdir reports --download
wgsextract methylation regions -i sample.cpg.bedmethyl.gz --ref hg38.fa \
  --build hg38 --preset imprinted-dmrs --outdir reports
```

- `promoters` uses primary-chromosome
  [NCBI RefSeq RS_2025_08](https://www.ncbi.nlm.nih.gov/refseq/MANE/) annotations
  for GRCh38.p14 and CHM13v2.0. It takes one transcript per gene locus: MANE
  Select, then RefSeq Select, then the longest exonic transcript; ties within
  a priority are resolved by accession (GFF feature ID for unaccessioned
  transcripts, after accessioned ties). The window is 2,000 bases upstream and
  500 transcribed-side bases from the 5′ boundary, clipped to each chromosome.
  The half-open windows are `[t−2000,t+500)` on `+` and `[t−500,t+2000)` on
  `−`; override the sizes with `--upstream` and `--downstream`.
- `cpg-islands` uses the **masked** UCSC `cpgIslandExt` track on assembled
  chromosomes ([hg38 SQL table](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/database/cpgIslandExt.txt.gz),
  [hs1 BigBed](https://hgdownload.soe.ucsc.edu/gbdb/hs1/bbi/cpgIslandExt.bb);
  [UCSC data terms](https://genome.ucsc.edu/license/)). Both tracks are pinned
  by SHA-256. The hs1 intervals and promoter starts are bundled. For hg38
  islands, the first run needs explicit `--download`; subsequent runs verify and
  reuse the cached table in the reference library's `methylation/` directory.
  The request sends only the public table name to UCSC, never sample data.
- `imprinted-dmrs` uses 14 bundled GRCh38 differentially methylated regions
  (DMRs), including imprinting centers and secondary DMRs. Use `--build hg38`
  with matching input and FASTA. T2T and GRCh37 are not supported for this
  preset; it never lifts coordinates over. The preset runs locally with no
  download and works with both pooled calls and `--partition-hp`.
  It reports methylation for research, not clinical imprinting results or
  X-inactivation. These intervals are separate from the broader `ancestry roh`
  review regions. HP1 and HP2 do not identify the parent of origin.
- BED positions are zero-based and half-open. A CpG belongs to a region when
  its reference C is inside, even when its G is outside. Overlapping regions
  each receive the CpG. Primary aliases (`21`, `chr21`, assembly accessions)
  are matched only via the build's assembly report and matching FASTA lengths.
  Plain bedMethyl has no reliable assembly header: you are responsible for
  giving the same build and FASTA. The command checks the available assembly
  metadata and the CpG context of calls that hit the selected regions.
- A CpG qualifies with at least five valid calls (`--min-valid-calls`), and
  a region needs at least three qualifying CpGs (`--min-cpgs`). The table gives
  expected, observed and qualifying CpGs, the fraction that qualify, median
  qualifying depth, valid and modified call counts, and three percentages
  from qualifying sites: `pooled_percent` weights by call
  count; `mean_percent` and `median_percent` give each CpG equal weight.
  `no_transcript`, `contig_absent`, `no_reference_cpgs`, `no_valid_calls` and
  `insufficient_coverage` leave percentages empty (null in Parquet), not zero.
  `--5hmc` is an explicit declaration that the source model called 5hmC and
  reports separate `m` and `h` rows. A missing code is marked
  `modification_not_tabulated` when the file contains the other requested code.
  Do not add valid depths across codes or use `--combine-mods` pileups.

The output is `<input stem>.<build>.<preset>.methylation.tsv`, or `.parquet`
with `--format parquet`. The result manifest records the reference,
annotation version and checksums, and the promoter and coverage rules.
Without `--partition-hp`, these are pooled, descriptive summaries.
For timing and disk measurements on public HG002 data, see
[methylation region resource estimates](resource_estimates.md#methylation-regions).
If you already have a site table and do not need haplotype comparisons,
summarize that table rather than running modkit again.

The [`imprinted-dmrs` BED](../src/wgsextract_cli/assets/methylation/hg38-imprinted-dmrs-v1.bed)
adapts [Mackay, Bliek, Kagami et al. (2022), Table 2](https://doi.org/10.1186/s13148-022-01358-9),
© The Author(s) 2022, under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The retained coordinates are based on [Monk et al.](https://doi.org/10.1080/15592294.2016.1264561).
We converted the source positions from 1-based closed to 0-based half-open
BED and removed footnote markers. The 37 bp `MEG3/DLK1:IG-DMR` row, which
cites a different coordinate source, is omitted; `MEG3:TSS-DMR` is retained.

### Split region summaries by haplotype

On Linux or macOS with modkit 0.6.4, add `--partition-hp` and pass the
coordinate-sorted, indexed BAM or CRAM from `call phase --haplotag`. The
alignment must retain its MM/ML tags and have HP tags on reads in the
selected regions. Use the original indexed alignment FASTA. The command
does not phase the reads again, and it does not fetch sample data.

```bash
wgsextract methylation regions -i phased/haplotagged.bam --ref hg38.fa \
  --build hg38 --preset promoters --partition-hp \
  --phase-blocks phased/phased.blocks.tsv --threads 4 --outdir reports
```

In this mode, the command writes `<input stem>.<build>.<preset>.methylation.hp.tsv`
or `.methylation.hp.parquet`, without keeping intermediate bedMethyl files.
The [row schema](../src/wgsextract_cli/assets/schemas/wgsextract.methylation-regions-hp.1.schema.json)
describes the output. Each region and modification has `combined`, `hp1`,
`hp2`, and `unphased` rows, with coverage thresholds applied independently.
`unphased` counts are the site-level `combined` counts minus HP1 and HP2;
they include calls without a usable HP tag. Use `observed_valid_calls` to
see counts even below the reporting threshold. An absent or low-coverage
partition has no percentage, not 0%.

- The `combined` row reports `shared_qualified_cpgs` and, when there are
  enough shared CpGs, `hp1_minus_hp2_pp`. This signed difference subtracts
  HP2 from HP1 in percentage points, weighting each group by its own valid
  depth on **the same CpGs**. It is not necessarily the difference between
  the two partition rows' `pooled_percent` values.
- A `single_ps` result requires one consistent PS among overlapping
  haplotagged MM/ML reads. It does not assert phase-block bounds. Provide
  `--phase-blocks` from the **same phasing run** to additionally require
  the entire region to fit within one matching block (`single_block`).
  `cross_block`, `missing_ps`, `phase_set_mismatch`, `outside_block`,
  `no_phased_reads`, `no_transcript`, and `contig_absent` leave the difference
  blank. The phase check conservatively includes reads overlapping the one-base right pad
  used to capture reverse-strand CpG calls.
- HP labels are local to the phase set. They do not identify maternal or
  paternal copies, and the result does not call imprinting.

The manifest records the modkit partition method, coverage cutoffs, and
whether a phase block table was used. The pinned UCSC annotation download
rules are the same as for the precomputed workflow.

## Phasing

`call phase` phases a sample's heterozygous calls with its own reads and writes
`phased.vcf.gz` (phased `GT` with `PS` phase sets), `phased.blocks.tsv` (one
row per phase block) and, with `--haplotag`, `haplotagged.bam`/`.cram` with
`HP`/`PS` read tags for haplotype-resolved views or methylation.

```bash
pixi install -e phasing          # WhatsHap and LongPhase; checked, not installed
wgsextract call phase --input sample.cram --vcf-input calls.vcf.gz --ref hs38.fa.gz \
  --outdir phased --haplotag
```

- `--phaser` chooses `whatshap` or `longphase`. Unset, LongPhase is used for
  Nanopore and PacBio reads (faster, and fewer switch errors below) when it is
  installed, otherwise WhatsHap. LongPhase is long-read only; short reads get
  WhatsHap and a `short_read_phasing` warning, since short reads link few
  variants.
- For a multi-sample VCF, use `--sample` or
  [configure a matching sample identity](usage.md#choosing-a-vcf-sample).
  If the reads' `@RG SM` differs from the selected sample, phasing stops. Existing
  `PS` values are dropped and recomputed, so a phased benchmark VCF
  (GIAB's `PS` is a string) can be re-phased.
- WhatsHap is single-threaded; `--threads` runs contigs in parallel.
- The result manifest records `heterozygous_variants`, `phased_variants`,
  `phased_pct`, `phase_blocks` and `block_n50_bp` (block span = last minus
  first phased position, as `whatshap stats` measures it).
- Linux and macOS only. LongPhase has no Intel-Mac build; WhatsHap is used there.
  On Linux ARM64 the phasing environment now installs a repaired LongPhase
  build that no longer needs OpenSSL 4 from the host. WGS Extract still
  refuses LongPhase 2.1.1 build `h02b7777_0`, which
  never finishes reading its options
  ([#2971, LongPhase ARM64 option parsing](https://github.com/WGSExtract/wgsextract-cli/issues/2971)).
  If you have that build, run `wgsextract tools get longphase` or use
  `--phaser whatshap`.

Measured on HG002 against the GIAB v4.2.1 phased benchmark
(`whatshap compare`, all assessed pairs), 4 cores:

| Reads, calls | Phaser | Time | Peak RAM | Hets phased | Blocks | Block N50 | Switch error |
|---|---|---|---|---|---|---|---|
| ONT R10.4.1 ~51x, whole chr20, Clair3 calls (91,909 hets) | LongPhase | 51 s | 1.3 GiB | 78.9% | 142 | 1.21 Mb | 0.10% (49/50,623) |
| | WhatsHap | 251 s | 0.8 GiB | 87.8% | 134 | 1.29 Mb | 0.34% (174/51,865) |
| PacBio HiFi, chr20:10-12 Mb, bcftools calls (1,457 hets) | LongPhase | 10 s | 0.2 GiB | 94.7% | 13 | 171 kb | 0 (0/1,346) |
| | WhatsHap | 30 s | 0.3 GiB | 97.5% | 10 | 206 kb | 0 (0/1,353) |

"Hets phased" counts every heterozygous record in the input, including Clair3's
low-quality ones; WhatsHap's block-wise Hamming distance on chr20 was 5.4%
against LongPhase's 0.8%. No whole-genome phasing run has been made; the
whole-genome call sets now exist
([whole-genome ONT requirements](#whole-genome-ont-requirements)). Scaling the chr20 time (about 2% of the genome),
LongPhase would take about 40 minutes on 4 cores.

## Repeat expansions

`health repeats` sizes the disease repeats of ExpansionHunter's catalog (HTT,
FMR1, C9ORF72, ... 31 on hg38, 30 on hg19) and puts each allele in
[STRchive](https://strchive.org)'s normal, intermediate or pathogenic range.
Nanopore and PacBio reads go to [LongTR](https://github.com/gymrek-lab/LongTR)
(GPL-2.0 in its repository, BSD-2-Clause on Bioconda), short reads to
ExpansionHunter, by the reads' platform. `--caller strkit` uses
[STRkit](https://github.com/davidlougheed/strkit) (GPL-3.0) instead.

```bash
pixi install -e longtr           # or -e strkit; checked, not installed
wgsextract health repeats --input sample.cram --ref hs38.fa.gz
```

- The output contract is the same for every caller: `<stem>.str.tsv` (or
  `<stem>.str.parquet` with `--format parquet` and PyArrow) with one row per
  repeat. There is a `repeat_outside_normal_range` warning per flagged repeat
  and the `repeat_caller` metric. GRCh37 has no NOTCH2NLC, so on hg19 its
  row reads "not available on hg19" with a `repeat_unavailable` warning. LongTR writes `<stem>.str.vcf.gz`; STRkit
  `<stem>.str.vcf` and `<stem>.str.strkit.json`. LongTR gives no confidence
  interval, so its `ci` column is `-`. Typed allele counts, intervals and
  support are in both formats and in `details.repeat_calls` in the result
  JSON; see the [manifest contract](result-manifest.md#repeat-calls).
- `--loci HTT,FMR1,AR` sizes only those case-sensitive catalog IDs. Selection
  preserves catalog order, including all variants of a compound ExpansionHunter
  locus. LongTR takes the ID from column 5 and STRkit from the `ID=` attribute
  in column 4. Any unknown ID is an error. Targeted runs add a hash of the
  selected IDs to the `.str` prefix, so they don't replace full-catalog
  results. A custom repeat gets a disease classification under any ID if its
  build, chromosome, interval and motif match a bundled disease repeat.
  Other measured sizes are marked `unclassified`, not `normal`. See the
  [matching rules](str-catalogs.md#when-a-repeat-gets-a-disease-classification).
- `--catalog FILE` accepts [portable custom repeat catalogs](str-catalogs.md)
  across both read types.
- The bundled catalog (`commands/health/str_catalog/`, rebuilt by
  `scripts/build_str_catalog.py`) uses ExpansionHunter's reference regions,
  so counts are in the units of the STRchive thresholds, with STRchive's
  extra motifs (RFC1's AAGGG, ACAGG, ...). Its sources are pinned by commit
  and SHA-256 in `provenance.json`: ExpansionHunter v5.0.0 (Apache-2.0) and
  STRchive v2.28.0 (MIT). NIPA1's motif is CGC on hg19 and GCG on hg38:
  GRCh38 inverted its region, and the motif follows the reference strand.
- The `allele_reads` column has each allele's reads (LongTR's MALLREADS,
  STRkit's peaks). An allele from a single read, under 10% of the repeat's
  reads, is "low support": LongTR makes such alleles (HG002's DMPK 11/19,
  truth 11/11). It doesn't count towards the status; when it alone would
  change it, the status adds "unconfirmed: one read suggests ..." with a
  `repeat_unconfirmed` warning. The limits are low because true expansions
  are thinly read: on the PureTarget set below, STRkit read a 1.2 kb DMPK
  expansion in 2 of 247 reads, and LongTR an FXN one in 1 of 1.
  When every called allele is low support, the status is `unresolved`, not
  pathogenic or normal. Expected ploidy is two autosomal copies and one X
  copy for males or two for females (from `--sex` or the sample's sex fact).
  `--x-copies 1|2` overrides the X copy count.
  A missing allele is not evidence of homozygosity: incomplete recessive
  calls are `unresolved`, even when the observed allele is expanded.
  Raw sizes remain in the table and caller files. These unresolved calls emit
  `repeat_unconfirmed`, count in `unconfirmed_repeats` rather than the normal
  range or `flagged_repeats`, and appear in the personal report's Repeat
  Expansions section.
  If clipped reads independently suggest an unsized expansion, the unresolved
  call also retains `repeat_outside_normal_range`, its `flagged_repeats` count,
  and the clinical-confirmation warning.
- LongTR has no threads; `--threads` runs chromosomes in parallel. It drops
  reads below mean base quality 30, which leaves most ONT R9.4.1 loci
  uncalled; R9 reads (named in the header) get an `r9_reads` warning
  suggesting `--caller strkit`.
- Aligners soft-clip expansions much longer than about 1 kb, and neither
  caller sizes clipped reads. When at least 3 reads (and 5% of them) are
  clipped by 100 bases or more at a repeat, its status says so and it is
  flagged, even as a no-call. STRkit realigns clipped PacBio HiFi reads and
  then sizes those expansions (it recommends that for HiFi only).
- TRGT refuses Nanopore reads and is PacBio-licensed, so it isn't wrapped.

Measured on HG002 ONT R10.4.1 (~51x, the #431 CRAM), 4 cores: about 10 s for
either caller after sex inference (2.5 minutes for this CRAM; `--sex` skips
it). Against the GIAB HG002 tandem-repeat benchmark v1.0.1 (assembly-based),
LongTR was within one repeat unit at 26 of the 27 repeats inside its
benchmark regions (96%) and STRkit at 24. The miss was DMPK, where LongTR
made a one-read allele of 19 units (truth 11/11). Outside the benchmark
regions, both read 24 CAGs on one HTT allele where the benchmark VCF has 19;
the reads agree with the callers.

On PacBio PureTarget data of 19 Coriell cell lines with known expansions,
every expansion under about 1 kb (HTT, ATN1, ATXN1, ATXN3, DMPK, AR, FMR1
premutation, PABPN1 with LongTR) was called pathogenic or premutation, at
TRGT's sizes once its wider regions are allowed for (STRkit missed the
PABPN1 one); the 1-3 kb ones (DMPK, FMR1 full mutations, FXN, RFC1)
were flagged by their clipped reads, and STRkit sized most of them.

## Adaptive sampling targets

`health panel bed` turns gene names and curated presets into a BED for MinKNOW's
adaptive sampling (or any targeted analysis), and `qc coverage --by`
reports how well a run covered it.

```bash
wgsextract health panel bed --list-presets
wgsextract health panel bed --preset pharmacogenes --preset hla --ref hg38.fa
wgsextract health panel bed --genes BRCA1,BRCA2 --gene-file my_genes.txt --pad-kb 50
wgsextract qc coverage --input run.bam --by panel_pharmacogenes_hla_hg38_pad100kb.bed
```

- **Genes.** Names are matched without regard to case against the bundled
  NCBI RefSeq annotations (public domain) for hg38 (GRCh38.p14, release
  RS_2025_08), T2T (CHM13v2.0, RS_2025_08) and hg19 (GRCh37.p13, RS_2024_09).
  A name that is a unique alias of one gene resolves to it with a warning.
  Every unknown or ambiguous name is reported at once, with suggestions, and
  nothing is written.
- **Presets.** `pharmacogenes` (PharmCAT's genes), `hla` (the classical MHC,
  GABBR1 to KIFC1), `autoimmune` (Cotsapas 2011's shared autoimmune loci plus the
  MHC), `acmg-sf` (ACMG SF v3.3's 84 genes) and `cardiac` (its cardiovascular
  genes). `--list-presets` prints each source and gene list.
- **Regions.** Each gene's span is padded by `--pad-kb` (default 100 kb each
  side: adaptive sampling decides on a read's first few hundred bases, so
  reads that start in the flank reach the gene), clipped to the contig, and
  overlapping or touching regions are merged. The BED has four columns:
  contig, start, end and the genes in the region. No strand is given, so both
  strands are targeted.
- **Build and names.** `--ref` (or the configured reference) sets the build
  and the contig names, so `chr1`/`1` and `chrM`/`MT` match the FASTA MinKNOW
  aligns to. A reference of another build than `--build`, or with other contig
  lengths, is refused. A chrM that isn't rCRS (UCSC hg19's 16,571 bp) is
  targeted whole, with a warning. For T2T mitochondrial targets, the command
  uses `samtools faidx` to check the reference sequence. If it cannot confirm
  rCRS, it targets all of chrM or stops if you requested `--no-merge`.
  Without a reference the BED uses `chr` names of `--build` (default hg38).
- **Size.** ONT recommends targets of no more than 5% of the genome, best
  around 1%, for the best enrichment. Each run reports the fraction and warns
  above 5%. At 100 kb padding on hg38, `pharmacogenes` is 0.21%, `hla` 0.13%,
  `autoimmune` 0.43%, `acmg-sf` 0.75% and `cardiac` 0.40%.

`--by BED` replaces the per-chromosome report with one row per target: mean
and median depth, the fraction of bases at 10x, 20x, 30x and `--min-depth`
(default 30), and whether the mean is below `--min-depth`. A summary gives the
on-target and off-target mean depth and their ratio, the enrichment. Overlapping
targets are each measured in full, but counted once on target; the mitochondrial
contig counts as neither on nor off target unless the BED names it. Depth
follows `samtools depth`'s defaults, like `--bins`: deletions and duplicates
don't count, overlapping mates do. BED contig names may use `chr1` or `1`
style either way.

The assessed scope defaults to **the whole alignment header**, not just contigs
with reads. For a regional BAM retaining a full reference header, explicitly
declare the assessed contig or 1-based inclusive interval with `--region chr20`
or `--region chr20:100001-200000`. With `--by`, every target must fit inside
that scope (outside targets are refused rather than silently clipped).
The off-target depth sum and denominator then use only assessed nuclear bases
outside the merged targets. Capture and whole-genome BAMs should retain the
whole-header default: unsequenced off-target contigs still count in the assay.
The scope is recorded in the manifest's `provenance.params.region`, the
`assessed_scope` metric and the text summary; regional output names include
the scope so they do not overwrite whole-header reports.

## Validation on GIAB HG002

ONT's public HG002 R10.4.1 run (`PAO83395`, giab_2023.05, sup v4.0.0 with
5mCG/5hmCG, about 51x by `samtools coverage`) was put through the CLI. The
[ONT registry](https://registry.opendata.aws/ont-open-data/) currently states
CC BY-NC 4.0. The historical terms for this May 2023 dataset are unspecified;
older WGSE provenance's CC BY-only wording does not establish commercial
permission. The steps were:

- `extract` a region from ONT's alignment;
- `reads realign` it to hs38 with the ONT preset;
- call variants with `call small --caller deepvariant`, `call small --caller clair3` and `call sv`;
- score the calls against GIAB.

Small variants were scored with hap.py (vcfeval engine) against v4.2.1 inside
its benchmark regions. SVs were scored with `truvari bench --pick ac --refine`
against v5.0q stvar inside its benchmark regions (the whole-genome run
was refined with `truvari refine -a mafft`, because POA alignment of 48 kb
regions exceeded 16 GB). The machine was a shared
8-core x86-64 Linux host, and each step ran with 4 threads.

| Region | Caller | SNV recall / precision / F1 | Indel recall / precision / F1 |
| --- | --- | --- | --- |
| chr20:10-15 Mb | `call small --caller deepvariant` | 0.9995 / 0.9996 / 0.9995 | 0.895 / 0.884 / 0.889 |
| chr20:10-15 Mb | `call small --caller clair3` (v410) | 0.9960 / 0.9991 / 0.9975 | 0.861 / 0.935 / 0.896 |
| chr20 (64 Mb) | `call small --caller deepvariant` | 0.9991 / 0.9994 / 0.9992 | 0.868 / 0.850 / 0.859 |
| chr20 (64 Mb) | `call small --caller clair3` (v410) | 0.9981 / 0.9991 / 0.9986 | 0.818 / 0.926 / 0.868 |

The 5 Mb slice has 6,037 truth SNVs and 1,018 truth indels; all of chr20 has
71,333 SNVs and 11,256 indels. Indel accuracy is limited by ONT homopolymer
errors, as is expected for R10.4.1 sup v4.0.0 at this depth.

| Region | `call sv` (Sniffles 2.8.1) | Truth SVs | Recall | Precision | F1 |
| --- | --- | --- | --- | --- | --- |
| chr20:10-15 Mb | defaults | 27 | 0.704 | 1.000 | 0.826 |
| chr20 | defaults | 802 | 0.783 | 0.956 | 0.861 |
| chr20 | `--tandem-repeats` (Sniffles TRF BED) | 802 | 0.708 | 0.912 | 0.797 |
| chr1-22, X, Y | defaults | 28,123 | 0.758 | 0.939 | 0.839 |

Before refinement, 193 of the 202 SVs missed on chr20 lay in tandem repeats.
190 were heterozygous, and 143 were insertions. The v5.0q benchmark includes
such repeat SVs; older benchmarks largely excluded them.

Time and peak memory on chr20 (278,216 reads), 4 threads:

| Step | Wall time | Peak RSS |
| --- | --- | --- |
| `extract --region chr20`, streamed over HTTPS from ONT's 100 GB CRAM | 3.7 min | 1.7 GB |
| `reads realign` to full hs38 (`--memory 512M`) | 40 min | 14.8 GB |
| `call small --caller deepvariant` (CPU container) | 31 min | 9.8 GB |
| `call small --caller clair3` | 10.5 min | 4.7 GB |
| `call sv` | 70 s | 0.7 GB |

`reads realign`'s peak is mostly minimap2's hs38 `map-ont` index. With the default
sort memory (about 1 GB per thread on a 30 GB machine) it exceeded a 14 GB
limit and was killed, so plan for at least 16 GB of RAM for ONT alignment.
`reads align` and `reads realign` now warn before minimap2 starts when its estimate does
not fit, and suggest `--threads` and `--memory` that do; see
[resource estimates](resource_estimates.md#minimap2-long-reads).
Scaled from chr20 (2.1% of the genome), a 51x whole genome on 4 threads would
take about 32 h to realign, 25 h for DeepVariant and 8 h for Clair3. The
whole genome was later realigned and called on larger hosts; see
[whole-genome ONT requirements](#whole-genome-ont-requirements).
The read-only features were run on ONT's whole-genome CRAM (PAO83395, 104 GB,
about 51x, GRCh38 analysis set), without realigning it:

| Command | Result on HG002 | Wall time | Peak RSS |
| --- | --- | --- | --- |
| `inspect --detailed` | Oxford Nanopore, male, hg38, 18,778 bp mean read length | 95 s | 0.5 GB |
| `lineage y` | J-ZS2721, inside J1-M267 and two levels below YFull's J-ZS2729 for HG002 | 3.5 min | 0.8 GB |
| `lineage mt` | H5a7 (Haplogrep quality 0.95) | 12 s | 0.2 GB |
| `microarray make --formats 23andme_v5`, 2 threads | 638,466 markers, 0.17% no-calls; 99.82% genotype concordance with v4.2.1 at 2.26 M benchmark sites (99.53% where the truth has a variant) | 31 min | 1.7 GB |
| `call sv`, 4 threads | 25,672 SVs; recall 0.758, precision 0.939 against 28,123 v5.0q SVs (table above) | 24 min | 5.6 GB |
| `methylation --region chr20` | 65.5% of 746,117 CpGs methylated (>= 5 calls) | 43 s | 1.7 GB |

`inspect --detailed` estimates short-read depth as mapped records x mean read
length. For long reads it instead samples 1 kb windows with `samtools depth`
([#427](https://github.com/WGSExtract/wgsextract-cli/issues/427)). Index
record counts include secondary and supplementary alignments, and an ONT
supplementary record carries the whole read. So on a chr20+chrY slice of that
CRAM the record estimate gave 85x for chr20 and 185x for chrY, while sampling
gives 56x and 28x. `samtools coverage` gives 53x over chr20's non-N bases.
chrY's typical depth is about 26x outside 1 Mb of satellite at up to 8,000x.
Unplaced, alt and decoy contigs under 1 Mb share one pooled sample, which
sets the Other row. Sampling needs the BAM/CRAM index: without one, `info`
warns, falls back to the record estimate and caches it until an index appears.
Unaligned reads have no depth to sample, so it is cached as zero.

### Whole-genome ONT requirements

The whole of `PAO83395.pass.cram` (103.7 GB CRAM 3.1, 7.93 M primary reads,
about 51x) was realigned to hs38 and called with both callers
([#431](https://github.com/WGSExtract/wgsextract-cli/issues/431)). Plan a
whole-genome ONT run from these numbers:

| Step | Host, threads | Wall time | Peak RAM | Disk |
| --- | --- | ---: | ---: | --- |
| `reads realign --format CRAM --memory 512M`, streamed from the URL, [chunked](#chunked-realignment) (26 chunks) | Apple M1, 16 GB; 7 | 21.4 h (457,208 CPU s) | 10.5 GB (minimap2; its index build alone 9.8 GB) | output 185.5 GB CRAM 3.1 (1.79x the input); preflight asked for about 211 GiB in the output directory with the index and the largest chunk |
| `call small --caller deepvariant --ont` (Google's 1.10.0 CPU image) | Ryzen 5 5600X; 10 | 11.3 h: make_examples 4.9 h, call_variants 6.2 h, postprocess_variants 12 min | not recorded | work directory not recorded (fitted in 150 GB); VCF 231 MB |
| `call small --caller clair3 --gpu` (Clair3 2.0.5 GPU image) | Ryzen 5 5600X, RTX 3090; 6 | 2.5 h: pileup 76 min, WhatsHap phasing 42 min, full-alignment 29 min | 15.2 GiB; GPU 6.1 GiB | **about 100 GiB** of temporary files in the output directory (below); VCF 79 MB |

- **Before you start.** `reads realign`, `call small --caller deepvariant` and `call small --caller clair3` print
  this computer's requirement in one line, and refuse to start without the
  disk, or the least RAM, it needs (`--no-preflight` overrides): for this CRAM
  on 7 threads, realign asks for about 221 GiB, 26 GiB of RAM and 21 h
  ([host requirement](resource_estimates.md#whole-genome-host-requirement)).
- **Slow chunks.** Most realign chunks took about 30 min; those holding
  pericentromeric satellite reads (chr1 q12, the chr4 centromere, chrX q with
  chrY and the alts) took about 2 h each.
- **Unchunked realign** would also need about 260 GB of sort spills beside the
  output; see [long-read disk](resource_estimates.md#long-read-disk).
- **Primary-only copy for calling.** Both callers read a primary-only
  CRAM 3.0 copy of the realigned output (81.4 GB), not the 185.5 GB CRAM 3.1,
  so their disk figures apply to that input. Older Clair3 builds can't read
  some CRAM 3.1 blocks (#604); Clair3 2.0.5 reads CRAM 3.1 directly. Given
  CRAM 3.1, DeepVariant's container stages a CRAM 3.0 copy itself and first
  requires free space of about 1.95x the input (about 362 GB for the 185.5 GB
  output), before its own work directory.
- **Clair3's GPU temporary files.** Clair3 2.0.5's GPU mode writes every
  full-alignment tensor (here 460 files of about 230 MB) before the GPU predicts
  any, then deletes them: about 1 GiB per 1% of the genome at 51x, and more
  for shallower reads. The CPU mode streams them. `call small --caller clair3` now estimates
  this space and refuses to start without it
  ([#811](https://github.com/WGSExtract/wgsextract-cli/issues/811); see
  [Clair3's temporary space](resource_estimates.md#clair3s-temporary-space)).
- **Scaling from a slice.** chr20 with `--gpu` and 6 threads took 599 s, which
  scales to about 8 h; the whole genome took 2.5 h. The earlier 4-thread
  projections (above) were 32 h for `reads realign`, 25 h for DeepVariant and 8 h
  for Clair3 on the CPU.

Accuracy against GIAB v4.2.1 inside its benchmark regions (`rtg vcfeval` 3.13
with `--ref-overlap`, PASS calls; SNVs are biallelic SNPs, indels everything
else):

| Caller | SNV recall / precision / F1 | Indel recall / precision / F1 |
| --- | --- | --- |
| `call small --caller deepvariant --ont` | 0.9986 / 0.9988 / 0.9987 | 0.880 / 0.863 / 0.871 |
| `call small --caller clair3 --gpu` (`r1041_e82_400bps_sup_v400`) | 0.9952 / 0.9977 / 0.9965 | 0.837 / 0.903 / 0.869 |

Clair3's lower SNV recall on the whole genome may come partly from its GPU
mode's handling of pileups deeper than 127x ([Clair3](#clair3-optional)).

### Read lengths and mapping rate

For ONT and PacBio input (by the read groups' `PL` or the read names, else
reads averaging over 410 bp), `info` also reports the read N50 and, with
`--detailed`, a read-length histogram and the percentage of reads that map
([#338](https://github.com/WGSExtract/wgsextract-cli/issues/338)). Neither
needs a full pass over a large file:

- The N50 and histogram come from the primary reads among the first 20,000
  records, which `info` reads anyway; QC-failed reads count too. When those are
  the whole file the N50 is exact; otherwise it is labelled an estimate.
- A file of up to 200,000 records has its reads counted exactly
  (`samtools flagstat`). For a larger one, the index counts mapped and
  unmapped records, but a long read often has several supplementary or
  secondary records. So the share of mapped records that are primary is
  sampled from records that start in evenly spaced 10 kb windows, at least
  1 Mb apart, which counts short split records as fairly as whole reads.
  Windows that sample their contig more densely, like chrM's, are weighted
  less. That turns mapped records into mapped reads. It needs the index and a
  mapped read, so unaligned input reports no mapping rate.

`info` warns (`short_read_n50`) when the N50 is under 3 kb, below the roughly
4 kb peak of buccal-swab ONT runs, and (`low_mapped_read_fraction`) when under
95% of reads map. Both are recorded in the result manifest, and the
`<input>_qc` table gains `read_n50` and `mapped_read_pct` columns. The older
`reads_mapped_pct` counts records, so it overstates long reads' mapping.

| Input | Read N50 | Mapped reads (`inspect --detailed`) | Truth (full pass) |
|---|---|---|---|
| ONT chr20 + chrY slice, 5.4 GB BAM, 500,591 records | 31,740 (estimate) | 100.0%, sampled (19 s) | N50 31,874; 100.0% |
| The slice's chr20:10-12M and chrY:2.8-7M reads, mapped to chr20 only | 32,412 (estimate) | 90.77%, exact; warns (14 s) | N50 32,114; 90.77% (98.3% of records) |
| HiFi chr20:10-12M slice ([#388](https://github.com/WGSExtract/wgsextract-cli/issues/388)) | 13,607 (exact) | 100.0%, exact (2 s) | N50 13,607; 100.0% |
| The same HiFi reads, unaligned | 13,607 (exact) | none (unaligned) | N50 13,607 |
| Whole genome, 104 GB CRAM, 7.93 M reads | 31,203 (estimate) | 99.80%, sampled (219 s) | N50 31,958; 99.79% |

Sampled instead of counted, the second row's mapped reads come to 90.61% from
420 read starts. The mapped-reads sample decodes only each CRAM record's flag,
position and CIGAR, which took it from 156 s to 46 s on the whole-genome CRAM.
The whole-genome truth took a 32-minute pass.
`qc vcf` ran on the chr20 DeepVariant VCF (106,665 PASS SNVs, Ts/Tv 1.74).

Small-variant calling on the whole genome was not part of this run (32 h of
realignment plus 25 h of DeepVariant on 4 shared cores); it covered what chr20
cannot: sex and haplogroup inference, the genome-wide microarray export and SV
calling across all chromosomes. The whole genome was later realigned and
called on larger hosts; see
[whole-genome ONT requirements](#whole-genome-ont-requirements).

### Data and CI fixture

- `tests/fixtures/ont_hg002/` (about 270 KB) holds 44 HG002 reads with their
  MM/ML tags, covering chr20:14,542,001-14,554,000 at about 27x, with that
  reference window and the truth calls in it: 18 small variants and one
  313 bp deletion. `tests/test_ont_hg002.py` aligns the reads with `reads align`,
  then checks:
  - platform detection, read groups and tag retention;
  - Sniffles finding the deletion;
  - DeepVariant choosing `ONT_R104`;
  - Clair3 calling exactly the truth variants, when Clair3 is installed.

  CI runs it in the `ont-hg002` job. `provenance.json` records the sources;
  `python scripts/ont_hg002_data.py fixture` rebuilds the fixture.
- `tests/fixtures/ont_hg002_phasing/` (about 260 KB) holds the HG002 reads over
  chr20:14,255,001-14,267,000, a window with 25 heterozygous sites and a
  haplotype switch, and the GIAB phased truth there. `tests/test_phasing.py`
  checks that both phasers recover the truth haplotypes and tag reads, also
  from CRAM; the `ont-hg002` job runs it with the `phasing` environment.
  `python scripts/ont_hg002_data.py phasing-fixture` rebuilds it.
- The 5 Mb slice and whole chr20 (in two parts under GitHub's 2 GiB limit;
  `samtools cat` joins them) are assets of the
  [`ont-hg002-data-v1`](https://github.com/WGSExtract/wgsextract-cli/releases/tag/ont-hg002-data-v1)
  release. [`docs/data/ont_hg002_manifest.json`](data/ont_hg002_manifest.json)
  lists them, and the GIAB truth files, with SHA-256 sums.
  `python scripts/ont_hg002_data.py fetch [NAME ...]` downloads and verifies
  them.

## CLI / GUI contract

No new option is needed for detection. Leave `--platform` unset for automatic
selection; explicitly sending `--platform illumina` disables it. The CLI logs
the detected platform. `info` recognizes `PL:ONT` even when read names were
renamed. BAM/CRAM variant callers share the same cached, file-revision-aware
platform resolver; detection alone does not qualify short-read callers for ONT.
GUI integrations should allow automatic platform selection and surface the
tag-preservation limitations above.
Expose `ONT_R104` and `--ont` for DeepVariant, preserve an unset model for
automatic selection, and show its chemistry and architecture restrictions.
For `call small --caller clair3`, expose `--model` (leave it unset for config or metadata
selection) and hide the command on Windows. For `call sv`, expose `--ont`/`--long-read`, leave `--caller` unset for
automatic Sniffles (ONT) or pbsv/Sniffles (PacBio) selection, and do not offer
pbsv for ONT input.
For `methylation pileup`, leave `--context`, `--5hmc` and `--combine-strands`
unset so `config.toml` applies, hide the command on Windows, and show its
bedMethyl and summary outputs.
The GUI repository is separate; these CLI changes do not update it.
