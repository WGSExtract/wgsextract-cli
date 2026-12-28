## Choosing and editing a config

`--config FILE` works anywhere on the command line and selects the file for
both reading and saving, before validation. An invalid unused default cannot
block a valid alternate file; a bundling tool can choose a separate config.
The CLI and desktop app otherwise share the users-workspace config described
above. Former per-user locations, still recognized for existing installs, are:

- macOS: `~/.config/wgsextract/config.toml` if that file exists, otherwise
  `~/Library/Application Support/wgsextract/config.toml` if present;
- Linux: `~/.config/wgsextract/config.toml`;
- Windows: `%LocalAppData%\theontho\wgsextract\config.toml`.

Saves are atomic; `wgsextract config` prompts only in an interactive terminal.
A save from the CLI or the desktop app waits while another is in progress,
holding a hidden `.config.toml.lock` beside the file, and keeps the other's
changes; after 60 seconds it fails, naming the lock.
If the selected file contains invalid TOML or is not UTF-8, the CLI stops and
reports the file path and error location. Correct the file or select a valid
one with `--config`.
Boolean values must be unquoted `true`/`false`, never `"false"`.
Threads accept a positive integer or `"auto"`; legacy numeric strings such
as `"4"` still work. Integer thresholds/TTLs require integers, not quoted
numbers or booleans. Memory (`"2G"`), paths and image names are strings;
`vcf_input_paths`/`server_allowed_paths` also accept string arrays.
Ports, job counts and thresholds must be in range; choice settings
(`server_mcp_transport`, `microarray_quirks`, `native_aligners`) must match
their listed choices. Aliases obey the same rules as canonical keys.

Invalid configured thread counts warn and use automatic threads, unless
explicit `--threads` overrides them; saves still require a valid count.
Other invalid types stop startup with one concise line naming key, file and
expected type. There is no `config set` or `config show` repair command:
edit the file, or choose a valid `--config PATH`, before rerunning even help
or `config`. Missing-setting defaults and valid values are unchanged.

## Example

```toml
# Defaults for --input and --outdir
input = "/data/datasets/joe/joe.cram"
outdir = "/data/wgse-out"

# FASTA (--ref); reference library; reference genomes only
ref = "/data/genomes/hs38.fa.gz"
reflib = "/data/reference"
reference_genome_library = "/data/genomes"  # default: genomes/ beside reference/

# One folder per person/sample, selected by --genome
dataset_library = "/data/datasets"

threads = "auto"  # Apple Silicon per-stage core plan; all cores elsewhere
memory = "auto"   # sort memory per thread; see hardware guide

# Optional external-tool overrides (otherwise use PATH)
haplogrep_path = "/path/to/haplogrep3"
haplogrep_tree = "phylotree-fu-rcrs"  # or phylotree-rcrs, mitotree-rcrs, yfull-mtree-rcrs
y_tree = "yfull"                    # or ftdna, isogg, [y_trees] id
vep_cache = "~/.vep"
```

Short keys are aliases: `wgsextract config` displays `input_path`,
`output_directory`, `reference_fasta`, `reference_library`, `cpu_threads`,
`memory_limit` and the other canonical names. Either spelling works;
explicit command-line options win for that run. Other settings include
annotation paths (`clinvar_vcf_path`, `gnomad_vcf_path`, `gnomad_sv_path`,
`gnomad_lr_sv_path`, `revel_tsv_path`, …), `mother_vcf`/`father_vcf`, and
the `[dev]` settings below.

By default the reference library is `reference/` in the app data folder
(the standalone installer's `app/` folder, or the source checkout root).
Reference FASTAs go in the sibling `genomes/` folder; an existing library
with genomes inside `reference/genomes/` keeps that layout. Set
`reference_genome_library` to choose a different genome folder.
A `--ref` FASTA chooses sequence.
When it is in the configured library's `reference_genome_library` (else
`genomes/`), that library supplies other assets. Only genomes and their derived
files go there; datasets belong in `dataset_library`. Otherwise the FASTA's
folder is searched first, then configured `reference_library`, for chains,
ploidy files, chip templates and annotations. Missing-file errors name the
searched folders. See [dataset discovery and example genomes](../sample-workspace.md#dataset-library).

For resource defaults, `memory = "auto"` uses up to 25% of effective RAM
(including Linux cgroup v2 limits) split across threads; `"2G"` sets a
per-thread budget, still subject to the sort caps. See
[threads and memory](../hardware.md#threads-and-memory) rather than treating it
as a whole-pipeline RAM cap.

## HTTPS for desktop remote access

Remote access is off by default. Before enabling it in the desktop app, you
can set both file paths under `[server]` in `config.toml`:

```toml
[server]
remote_tls_cert = "~/certs/fullchain.pem"
remote_tls_key = "~/certs/private.pem"
```

These settings select HTTPS for the separate remote listener only. They do
not enable sign-in or change the desktop loopback address or the CLI job
server. Omit both to use HTTP. The daemon expands `~` and resolves relative
paths from the folder of the active `config.toml`. Specify the file paths,
not the contents. Use a PEM certificate chain (server certificate first) and
its matching unencrypted PEM private key. Keep the key outside shared folders,
readable only by its owner. On macOS and Linux the daemon logs a warning for
group or other permissions.

Restart the app after changing either setting or replacing either file.
The daemon also reloads both files when you enable remote access or change
its password. It does not monitor the files or renew certificates. If either
file is missing or invalid, remote access cannot start. A failed change leaves
the previous listener running with its previous settings.

When moving from HTTP to HTTPS, change the remote access password to end
all previous sessions. Devices must sign in again over HTTPS. The app checks
certificate dates when it loads the files. If a certificate expires while the
app is running, it keeps serving that certificate until you reload it. Remote
access will not start with an expired certificate.

If you start `wgsextractd` manually, keep the default `--host 127.0.0.1`.
With `--host 0.0.0.0` or `--host ::`, the separate desktop port can also
accept remote sign-in over unencrypted HTTP, even when the remote port uses
HTTPS.

## HTTP job history

The HTTP job server keeps the latest 100 finished jobs with their logs.
Above that minimum it prunes the oldest history once the saved records, logs
and their index exceed 64 MiB. To change the defaults for the next server
start, use top-level settings:

```toml
server_job_history_min_jobs = 100
server_job_history_max_bytes = 67108864
```

Both settings take nonnegative integers. The storage limit is a target:
recent jobs, resumable jobs and saved result records can take it over budget.
Outputs and manifests outside the job store are untouched. See
[Job history](../server.md#job-history-retention) for the policy and `serve`
overrides.

## Temporary files and atomic outputs

Set `temp_directory = "/data/scratch"` or pass `--tmp-dir DIRECTORY` for
samtools sort spills, GATK temp files and realign staging.
It must exist and be writable. Each run owns a workspace, normally removed
on success/failure; final files stay in `--outdir`. If realign fails after
extracting FASTQs, it retains the workspace and prints `--r1`/`--r2` reuse
paths; remove it after recovery. `--keep-fastq` instead keeps extracted reads
in the output directory. Unset defaults/tool arguments are unchanged.
Native pbmm2's sorter cannot honor this option: omit it or use minimap2.
This controls placement/capacity, not promised speed.

For large runs, put `temp_directory`, `reference_library` and
`reference_genome_library` on a fast local SSD with plenty of space. Source
BAM/CRAM files and final `--outdir` may live on a slower external or network
drive. If no temporary directory is set, alignment, realignment and sorting
can spill into `--outdir`, so set one explicitly when the output is on a share.

Keep scratch, references and active outputs out of cloud-synced folders.
Alignment, sorting and variant callers warn about known cloud-sync paths or
network-mounted scratch and references using local system information only.
The warning codes are `cloud_synced_storage` and `network_storage`. Warnings
do not block the run or guarantee that an unflagged path is local.

### SSD working copies

Sampled, regional and target coverage, indexed or multi-pass bcftools
SNP/indel calling, whole-genome ancestry admixture (`ancestry admixture`) and
contamination estimation (`qc contamination`), targeted lineage/forensic
callers (`lineage mt`, `lineage y`, `lineage y-private`, `lineage y-str`,
`report hirisplex-s`), and chunked long-read realignment can read a verified
copy or bounded temporary slice on a local SSD. The cache keeps
the original input and sidecar indexes untouched. Results, VCF headers,
run provenance, and My Genomes still record the original archive paths.
Whole-file streaming coverage and one-pass alignment extraction do not
trigger a cold copy in `auto`.

```toml
[storage]
working_copies = "auto"        # auto, always or never
working_copy_dir = "/data/ssd" # parent of the private cache; optional
working_copy_max_size = 250    # GiB per cache; 0 prevents new copies
working_copy_idle_hours = 24   # since the last job released its copy
```

For full-file copies, `auto` keeps sampled and single-pass readers on the
original and reuses a verified copy for concurrent-region or multi-pass reads.
To make a new full copy in `auto`, that reader must plan to cover the full
input (100% of its addressable bases) and the original must be on a known
rotational, USB/removable or network volume. Overlapping regions count once;
an unknown scope cannot trigger a cold full copy. When a whole-genome parallel
reader (`ancestry admixture`, `qc contamination`) falls back to reading
directly from slow storage (for example under `working_copies = "never"`, or
when the alignment or reference FASTA exceeds the SSD budget), its worker
concurrency is capped to 1 to avoid multi-way disk-head seeks. Realignment
mapper threads do not qualify on their own: the current chunk reader reads
one chunk at a time.

For narrow targeted operations covering at most 15% of the genome (such as
`chrY`, `chrM`, or bounded marker loci), WGSE first reuses an already-cached
full SSD copy if present (zero copy cost). Otherwise, when reading from slow
storage under `auto` (or any source under `always`), it admits a volume-locked
byte budget and streams a disposable indexed BAM slice onto SSD, enforcing the
admitted byte cap during extraction and indexing and removing the slice as
soon as the job finishes. Wider partial scopes (> 15% and < 100%) do not
extract a disposable slice and instead follow the full-copy policy (reusing an
existing full copy when present, or reading the original directly in `auto`).

A cold copy reads the entire input before analysis starts, so small jobs
may take longer even with several readers. On one public 30× BAM, four-worker
SNP+indel calling measured:

| Scope | USB archive | Cold NVMe, including copy | NVMe reuse |
| --- | ---: | ---: | ---: |
| 44 Mb parallel sizing slice | 126.70 s | 357.37 s | 115.99 s |
| Whole genome | 8,336 s | 6,002 s (209 s copy) | 4,726 s |

Variant records matched. The whole-genome runs were in fixed order and
the archive phase saw signs of heavier host contention, so the results do
not isolate the storage speedup. The follow-up alternated cold and archive
in ABBA order on two separate 320 Mb scopes (about 10% each):

| Condition | Wall time | Copy/setup | Calling only |
| --- | ---: | ---: | ---: |
| Cold A | 647.11 s | 131.99 s | 515.11 s |
| Archive A | 492.99 s | <0.01 s | 492.99 s |
| Archive B | 492.38 s | <0.01 s | 492.38 s |
| Cold B | 690.66 s | 205.23 s | 485.43 s |

Paired variant records matched. Linux file-page eviction was requested, but
the storage pool's cache could still be warm. Calling alone was slower on
SSD in one pair and faster in the other, so the data did not support
extrapolating a break-even point for partial inputs. Auto therefore requires
full scope; this is a conservative admission rule, not a speed guarantee.
See [the benchmark record](https://github.com/WGSExtract/wgsextract-cli/issues/2082).

`always` opts into copying, including for a short regional or sequential
read; `never` reads the original. The cache does not copy to the same
volume or an unidentified destination. Auto creation needs room for the
copy and the job's estimated temporary and output files on the SSD, with
at least 1 GiB or another 10% of that demand free, whichever is greater.
Jobs using the same account and per-user application data directory share
space accounting across cache directories in the same free-space pool.
On Linux, this groups Btrfs subvolumes by filesystem UUID (or mount source
device path if the UUID is unavailable), and ZFS datasets by pool name. Other
filesystems, or Linux mounts that cannot be identified, use the device ID
(`st_dev`, the volume serial on Windows). On macOS, distinct APFS volumes in
one container are accounted for separately. Jobs using other accounts or
per-user application data directories do not share reservations.

Admission includes other jobs' temporary and output estimates and copies still
in progress. A job's estimate is counted once even when both reads and
reference are cached. Only idle copies in the chosen cache can be evicted to
make room. A new copy that cannot fit does not displace usable idle copies or
bypass the refusal through another cache in that pool.
bcftools reads the original alignment when its read groups lack a stable
sample name, so path-derived sample IDs and ploidy selection do not change.
Without an explicit directory, the CLI tries `temp_directory`, then `temp/`
under its state directory. Choose a directory private to your account, especially
on Windows where the cache inherits its parent's access permissions.

For a single run, pass `--working-copies`, `--working-copy-dir`,
`--working-copy-max-size` or `--working-copy-idle-hours`. Subcommands
launched by that run inherit the overrides. Set `--outdir`
separately if your archive must stay read-only; the cache does not change
normal output placement or the command's input-index requirements.

An unchanged, verified copy can be reused by concurrent jobs. Active copies
cannot be removed. Idle copies are dropped oldest-first under space pressure
or after the idle limit. The HTTP server checks once a minute; without a
running server, the next cache use performs cleanup. Interrupted copies
are discarded when the cache is next checked, including during admission to
another cache on the same volume. See the [local server's
working-copy routes](../server.md#working-copies) to list or remove idle copies.

BWA/bwa-mem2 indexes require all nonempty index files, build under an exclusive
lock with a staged prefix, and rebuild after interruption rather than trusting
partial files. See [hardware-specific index requirements](../hardware.md#cpu-aligners)
for native versions that do not need `.0123`.

`reads align` always validates and publishes atomically, even with `--no-atomic-output`,
so validation failure preserves previous alignments. `consensus apply` also stages
its FASTA, indexes, and requested chain beside their destinations; if generation
or indexing fails, the previous files are unchanged. A hidden lock file stays
in the output directory so concurrent retries cannot mix results.
`--atomic-output` (or
`atomic_outputs = true`) opts realign, SNP/InDel/GATK/FreeBayes callers and
main extract writers into rename publication, with indexes generated afterward.
Failed writes preserve previous files. Other commands keep the opt-in default:
staged paths alter tool provenance headers and can need extra disk.
`--no-atomic-output` disables their configured opt-in, not alignment or consensus
safety.
This adds no resume/skip behaviour; see [step journals](../step-resume.md).

## Keep-awake

`--keep-awake` or `keep_awake = true` requests idle/sleep inhibition until
exit. `--no-keep-awake` overrides config, including delegated analyze,
annotation-chain and benchmark commands; `keep_awake = false` is the default.
macOS uses `caffeinate`, Linux uses already-installed/permitted
`systemd-inhibit`, and native Windows uses `SetThreadExecutionState`.
Missing helpers, denied permissions or cleanup errors never fail the run.
This prevents automatic sleep, not shutdown or forced/manual suspension;
display sleep is allowed. Report-only help/config/deps never inhibit sleep.

## Network mode

Set `network_mode = "full"` (the default), `"low"` or `"off"`. Use
`--network` to override the setting for one run. In low mode, pass
`--allow-large-download` to confirm a bulk transfer. In off mode, no transfer
opt-in can override the block. The mode never replaces `--download` or any
other operation-specific consent. See
[Privacy and network access](../privacy.md#cli-network-mode).
