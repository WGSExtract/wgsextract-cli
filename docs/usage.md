# Running commands

Start with the [README quick start](../README.md#quick-start).
For every command and its outputs, use the generated [command reference](https://wgsextract.github.io/wgsextract-cli/commands.html).

## Finding a command

`wgsextract --help` orders core commands by workflow:
`inspect` → `microarray` / `lineage` → `reads` → `call` →
`consensus` → `annotate` → `vcf` → `report`. Setup (`ref`, `data`, `tools`, `library`, `config`)
follows; advanced commands (optional or hard-to-install tools, format repair,
benchmarks) are listed by name. The command reference starts from what you
have: BAM/CRAM, FASTQ, VCF or a raw-data file.

- `wgsextract help --all`: one line per command, grouped by tier;
  `help --all vcf` limits it to a group.
- `wgsextract help call small` or `wgsextract call small --help`: options, examples
  and outputs. `--help-all` adds tuning and unusual-data options.
- `wgsextract help topics`: concepts, including `help references`,
  `help dataset-library`, `help exit-codes` and `help manifests`.
- `wgsextract help`: the complete command tree.

For agents, navigate **index → command**. `help --all --json` is the compact
`wgsextract.help-index/1` index: paths, summaries, tiers and key flags.
`help <command> --json` is `wgsextract.help/1`: typed options, choices,
defaults, examples and outputs, plus an `input_schema` for commands on the
[typed API](https://wgsextract.github.io/wgsextract-cli/api.html). Index flags are discovery hints, not complete invocations.
`help --all --json --full` opts into the complete schema dump.
Fields may be added within a schema version; renaming or removing one requires
a new version.

Mistyped commands, options and choices exit 2 with a “Did you mean” hint.
On a terminal, some commands print “Next:” suggestions on stderr, never with
`--json`, `--quiet` or piped output. Piped help is plain text; `NO_COLOR`
disables colour.

## Options and results

Global options (`--input`, `--outdir`, `--genome`, `--ref`, `--threads`,
`--memory`, `--json`, `--quiet`, `--debug`, `--log-file`, and those in
`wgsextract --help`) work before or after a command, at any depth.
`wgsextract call small --input x.bam` equals `wgsextract --input x.bam call small`.
Different values before and after the command are a usage error; repeated
in the same position, the last wins. A command's help lists globals in one line.

Try a small region (`--region chrM`, where supported) before a whole genome.
Large jobs can take hours and hundreds of gigabytes; see
[resource estimates](resource_estimates.md). Exit code 1 means a general
failure, 2 a usage error (including missing input), and 3 a recognized
missing prerequisite such as a tool or reference genome. Some missing data
still cause exit 1. In scripts, check for any nonzero exit and read the
[error details](error-codes.md) before retrying.

Literal regions use 1-based positions. `chr20` selects the whole contig,
`chr20:1000000` selects one base, and `chr20:1000000-2000000` includes both
endpoints. Use `chr20:1000000-` to select from a position to the end or
`chr20:-5000` to select bases 1 through 5,000. You can group digits with
commas, as in `chr20:1,000,000-2,000,000`. Commands that accept a list use
commas between regions, except CPU DeepVariant, which uses spaces. Use
a BED file where supported to disambiguate a contig name from a coordinate
or a thousands group. BED coordinates are still 0-based and half-open.

When a command prepares a BGZF-compressed VCF for indexed access, it rebuilds
the sidecar indexes if any are older than the VCF. If a rebuild fails, the
command stops instead of using the old index. If the input directory is
read-only and needs a refresh, copy the VCF without its `.tbi` and `.csi`
files to a writable directory and retry. VCFs with coordinates beyond TBI's
range use CSI instead. Keep `.vcf.gz` and `.vcf.bgz` files with the same basename
in separate directories if they use a shortened index name such as `sample.vcf.csi`.
Preserve matching indexes when moving a VCF: file dates alone cannot tell whether
the pair matches.

File-writing commands record `manifests/<output>.manifest.json` inside the
output directory: inputs and outputs
with cheap fingerprints, metrics, structured warnings and provenance
(versions, parameters, reference and timing). `--json` prints the result
document instead of human output; logs stay on stderr.
See the [`wgsextract.result/1` schema and codes](result-manifest.md).
The typed `wgsextract_cli.api` returns a `Result`; migration includes `info`,
`call small`/`indel`, `lineage` and `microarray`.

Outputs use the full input stem: `HG002.chr20.bam` produces
`HG002.chr20_sorted.bam` and `HG002.chr20_coverage.tsv`.
Use `--outdir` to choose a folder for this run, or set `output_directory` in
`config.toml`. With neither set, results go in `WGSEv6/` beside the primary
input, including inputs selected with `--genome`. Inputs already in `WGSEv6/`
or the older `wgse/` reuse that folder. See the
[output location rules](standards/output-locations.md).
Detected sample sex, platform, build and depth are fingerprint-bound facts in
[`wgsextract.sample.toml`](sample-workspace.md), reused rather than redetected.
Correct them with, for example, `wgsextract library facts set --genome ID --sex Female`.

Long workflows (`reads realign`, `call small --caller deepvariant`, `workflow run`) keep
verified steps in `.steps.json` journals. Rerunning after a crash, Ctrl-C or
OOM skips completed steps. `--dry-run` explains the plan, `--force-step STEP`
reruns that step and later ones, and `--force` reruns all. See [resuming](step-resume.md).

`workflow run` uses `vcf_input_paths` from config only when you
don't select inputs. A configured `input_path` can be used alongside these
VCFs. With a BAM/CRAM selected via `--input` or `--genome`, it calls variants
from that alignment unless you supply matching `--vcf-inputs` or use
`--skip-calling`.

When VCFs in one comprehensive run would have the same output name, each
gets a numbered suffix. VCFs whose names don't collide keep their usual
output names. The summary shows the source paths when filenames match.
The manifest records the source path as `source_vcf` on each
significant-variants output.
If an output using the usual name would overwrite a selected input, use a
different `--outdir`.

`wgsextract report make --genome ID` reads earlier manifests without running tools.
Its local HTML, Markdown, JSON and findings table cover overview/QC, Y/mtDNA,
pharmacogenomics (including HLA-A/B), ClinVar pathogenic calls in ACMG SF v3.3
or chosen genes (including recessive carrier/biallelic status), and microarrays.
Findings link confidence and evidence; unrun sections show the next command.
These are technical results, not diagnoses. See [personal reports](personal-report.md).

For other programs, [`wgsextract serve`](server.md) exposes local HTTP/JSON
on 127.0.0.1 with a per-launch token, background jobs, progress, cancellation
and OpenAPI, or MCP (`--mcp`, stdio or streamable HTTP). Requests can access
only allowed folders.

`sign create` writes `SHA256SUMS`, also readable by `sha256sum -c`.
`--key` signs it with `ssh-keygen -Y sign`; `sign verify` checks the signature
against a trusted key, then re-hashes every file.
On Windows, some builds of the inbox OpenSSH hang while verifying signatures.
`sign verify` first checks Git for Windows in Program Files and the Windows
inbox OpenSSH. If neither works, it looks for `ssh-keygen.exe` on `PATH`.
For a custom install, add its directory to `PATH`.
Signing still uses `ssh-keygen.exe` from `PATH` so it can use your SSH agent.
If signing does not finish within one minute on Windows, it fails without
leaving a signature. To use Git for Windows for signing, put its `usr\bin`
directory ahead of the inbox OpenSSH on `PATH`.
Unsigned checksum verification does not need OpenSSH.

## Choosing a VCF sample

Commands that read one person's genotypes use the only sample in a
single-sample VCF or BCF. For a multi-sample file, pass `--sample NAME`
(or a labelled/role-specific option for `vcf compare` and `vcf trio`).
Without that flag, the command tries `vcf_sample` in the input's
`genome-config.toml`, then the `vcf_sample` setting in `config.toml` if no
workspace setting is given, or the sample workspace's folder name if neither
setting is present. The chosen identity must match exactly one column,
including case. If it doesn't, the command lists the available samples
instead of assuming the first column.
When `vcf merge` or `workflow run` takes a multi-sample input, its
resolved sample name must match across inputs; it will not rename another
person's calls to match.

Site-only readers such as `lookup gene` and `vcf export` can still describe
VCFs without genotypes. Cohort analyses, relationship analysis
and VCF header inspection still read all samples by design. Site annotation
keeps all samples unless the output is explicitly a single-person confidence
VCF; a structural-variant frequency VCF keeps all samples while its table
reports the selected sample's genotype.

## Progress and logging

Alignment/realignment and GATK scatter print a stderr heartbeat every 60 s:
processed versus expected reads when known, or completed shards, elapsed time
and rate-based ETA. Sampled FASTQ counts are estimates; reaching the count
does not mean sorting/indexing finished. This changes neither stdout data,
tool arguments nor genomic files. Contig-parallel calling (`call small`/`indel`
and multithreaded `microarray`) reports each completed contig on the terminal
progress line and as a `contig` event.

Persistent logging is off by default. Choose a **new, dedicated** path:

```sh
pixi run wgsextract inspect --input sample.bam --log-file out/run.log
```

Or set `log_dir = "~/wgse_logs"` in `config.toml` for unique per-run logs.
The directory keeps its newest 100 generated logs and removes older ones.
The UTF-8 DEBUG log contains Python diagnostics and pipeline/scatter messages.
`run.log.provenance.json` records argv, the starting working directory,
CLI/platform versions, tool commands and versions, and small reference-index signatures. It is available during
the run and finalized on normal exit or handled failure; a hard kill may leave
`running`. Existing logs are never truncated. `--quiet` suppresses console
information, not file logging.

Review logs before sharing: diagnostics may contain private paths or URLs.
Logging captures no environment, installs no tool and never hashes full genomes.

## Inspecting an alignment

`info` recognizes native Element AVITI
[Bases2Fastq read names](https://docs.elembio.io/docs/bases2fastq/outputs/#seq-identifiers-sequencing),
including legacy AV serials and `_AVITI` model suffixes. Accession-renamed
reads may remain `Unknown`.

`info` samples reads near chr1:20 Mb to report duplicate marking and fraction,
binned versus full-resolution base qualities, and ALT-aware mapping.
Callers, `microarray` and `vcf trio` warn about ALT-unaware inputs or absent
duplicate marking, as found in WGS Extract v4 alignments; `reads realign` fixes both.
Below 10x genome-wide, detailed info measures the depth over the reference
library's exome regions (GRCh37 and GRCh38): a file 10x or more deep there and
five times deeper than across the genome is reported as `Sequencing Type: WES`
with its `ARD (WES)` depth, not warned about as low coverage. Missing-reference errors
name the library install command when the alignment matches a catalog model;
no reference is downloaded automatically.

When inspecting BAM/CRAM alignments with `inspect` or `qc coverage`, `--ref`
takes a FASTA, a library folder or a genome ID from `ref list`, such as
`--ref hs37d5`. Other commands take a FASTA or a library folder. A genome ID
names that genome in the library `ref list` shows, which is the library of
your `reference_fasta` setting when one is set. It fails with exit code 3 when
the genome isn't installed, or is installed without a readable `.fai` (and
`.gzi` for a compressed FASTA) index. It fails with exit code 2 when it
doesn't match the alignment, naming the matching genome when known. This
also covers the masked and unmasked T2T CHM13 v2.0 (`T2Tv20` and `T2Tv20u`),
told apart by the header's chrY checksum. A `--ref` value that is none of
these fails with exit code 2. Each check runs before any cached metrics are
shown. A FASTA that is only online is not read until you approve it, as with
any reference. Genome IDs are for the command line only; the desktop app
and server still take a FASTA path. Without `--ref`, these commands find a reference only through
`reference_fasta` or `reference_library`; using installed references
automatically is tracked in
[#2886](https://github.com/WGSExtract/wgsextract-cli/issues/2886).

`qc coverage --bins` replaces the normal summary with per-contig
counts/fractions at depth **0 / 1–3 / 4–7 / 8+**, also written to
`<input>_coverage_bins.tsv`. It includes unread contigs; `--region` makes
fractions describe that interval. One streaming `samtools depth` pass writes
no per-base depths. As in WGS Extract v4, base/mapping thresholds are zero;
unmapped, secondary, QC-failed and duplicate reads and deletion bases are
excluded, while overlapping mates count separately. A whole contig's
reference N bases are shown as `Model N Len` and left out of the fractions'
denominators, once (v4's double N subtraction is not reproduced); `Depth 0
bases` still counts them. A partial `--region` keeps every coordinate. N
counts are each reference's own, measured from its FASTA (see [reference
genomes](reference-genomes.md#n-counts)) and applied only to contigs of the
measured length; without them an `n_counts_unavailable` warning says breadth
and depth include the N gaps. The printed rows are TSV (CSV with `info --csv`).
`--with-bins` also runs the normal coverage summary but shows the bin table
(v4's "Bin Coverage by Sequence Name") in its place, and reuses up-to-date
whole-file reports, applying the current N counts; `inspect --detailed` then
shows that run's breadth. Breadth everywhere is likewise a share of the non-N
bases. Without `--bins`, summary and cache behaviour are unchanged.

Depth parsing uses bounded 8 MiB binary chunks and byte operations, not
per-base Python parsing or NumPy; TSVs and filters are unchanged.
CRAM bins require an existing FASTA from `--ref`, config or the library:
missing references fail before decoding, never triggering htslib downloads.
`--by panel.bed` instead writes per-target mean/median depth, fractions at
10x/20x/30x and `--min-depth`, plus on-/off-target enrichment, as
`<input>_<bed>_target_coverage.tsv` and `_target_summary.txt`;
see [target coverage](ont.md#adaptive-sampling-targets).

Disk preflight counts records from single-reference CRAM 3.0/3.1 container
headers, falling back to `samtools idxstats` for other versions, multi-reference
containers or invalid headers. Totals include placed and unplaced unmapped
reads. Detailed info and sex inference still use idxstats: container totals
cannot distinguish mapped from placed-unmapped reads.

## Reporting a problem

`report-issue` prepares a pre-filled [GitHub issue](https://github.com/WGSExtract/wgsextract-cli/issues/new/choose):

```bash
wgsextract report-issue
wgsextract report-issue --last-failed
wgsextract report-issue --run out/sample.vcf.gz.manifest.json --print
```

It includes command, exit code, error, warnings, last 40 log lines, CLI
version/install type, OS, CPU, RAM, free disk, tool versions and changed settings.
Local redaction removes home/user/computer names, sample/file/read names
(including Parquet and SQLite variant-table filenames), genotypes, VCF records,
sequences, emails, tokens and secrets; paths become
placeholders such as `<path>/<file>.cram`. Sex and haplogroups are never included.
If batch names cannot be collected reliably, a warning asks you to check the
report before sharing it; readable current-folder candidates still contribute
names to redact.

Nothing is uploaded. The report and link are printed, and the complete report
is saved as `issue-report-<time>.md` in the data folder's `state/reports`,
beside `reference` and `genomes` (or `state_directory`, or `--outdir`).
The browser opens only after yes or `--open`; `--print` never opens it;
`--json` exposes the result to scripts. Links stay below 8,000 characters
(`--max-url-length`); log tail, then warnings, settings and tool versions are
shortened with an omission notice so you can paste from the saved file.
Review before submitting. Python callers use
`api.support.build_issue_report(api.ReportIssueParams(...))`; see [API](https://wgsextract.github.io/wgsextract-cli/api.html).
