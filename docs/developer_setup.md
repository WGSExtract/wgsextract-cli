# Developer setup

## Set up a machine

macOS or Linux:

```bash
git clone https://github.com/WGSExtract/wgsextract-cli.git
cd wgsextract-cli
./scripts/dev_setup.sh
```

Windows (PowerShell; no WSL or MSYS2 needed):

```powershell
git clone https://github.com/WGSExtract/wgsextract-cli.git
cd wgsextract-cli
powershell -ExecutionPolicy Bypass -File scripts\dev_setup.ps1
```

The script needs only git (and the Xcode Command Line Tools on macOS). It:

1. Installs [Pixi](https://pixi.sh) for your user if it's missing. Pixi provides Python and every bioinformatics tool.
2. Installs the `default` and `dev` Pixi environments exactly as locked in `pixi.lock`. The first run downloads a few GB.
3. Installs [just](https://just.systems) with `pixi global install just` if it's missing.
4. Installs the pre-commit checks (ruff, shellcheck, gitleaks, whitespace) and
   the commit-message hook once for the clone and all its worktrees.
5. Runs `wgsextract --version`, `wgsextract tools check` and the quick smoke tests.
6. Lists anything else worth having: a git identity, the GitHub CLI (`gh`), and an AI coding agent.

Commit hooks also check changed test lines for test smells, changed text
files for retired command names, changed Python files for Ruff
modernization counts, and changed GUI tests for stale English locators.
Changing `pyproject.toml` or the modernization baseline runs the full Ruff
count check because either can affect other files.
CI still checks the full PR diff or repository, as appropriate.

Pixi **0.82.0 or newer** is required (declared in `pixi.toml`, kept in
agreement with CI). Setup checks existing installations before loading the
manifest; it never updates them automatically. If yours is older, run
`pixi self-update` and rerun setup.

`tools check` marks tools in optional Pixi environments (GATK, VEP, DeepVariant, ...) as missing. That's expected: install one when you need it with the `pixi install` command `tools check` prints. When the script installs Pixi or `just`, open a new terminal before using them (or add `~/.pixi/bin`, `%USERPROFILE%\.pixi\bin` on Windows, to `PATH`). Rerun the script at any time; `just setup` does the same once `just` is installed. `--skip-tests` (`-SkipTests` on Windows) skips the smoke tests.

### Commit hooks in linked worktrees

If your clone already has hooks from `pre-commit install`, replace those
launchers once without rerunning all of setup:

```sh
pixi install --locked -e dev
pixi run --locked --no-install -e dev python scripts/install_commit_hooks.py
```

In each new linked worktree, run only `pixi install --locked -e dev`. Then
use plain `git commit`; each hook runs with that worktree's locked dev tools,
even if the worktree that installed the hooks is gone. The launcher looks for
Pixi on `PATH` and then in its usual per-user install directory. Individual
checks call the tools in that worktree's `.pixi/envs/dev` directly (`lint`
for zizmor). If a tool is missing, or `pixi.lock`, `pixi.toml` or the installed
environment changed since a check last passed through Pixi, the check uses
`pixi run --locked` with the same environment instead, which updates it first.
It never uses a system copy. Do not rerun
`pre-commit install` for the commit hooks: it records the installer worktree's
Python path again.

The first type check in a new worktree, including the one in the commit hook,
copies `.mypy_cache/<platform>` from another worktree of the clone. It picks the
recent cache whose commit differs in the fewest Python files, and only one with
the same mypy version and `[tool.mypy]` settings. Each worktree then writes to
its own copy. mypy hashes every source file before it uses a copied result, so
the outcome matches a check without a cache. An existing cache is never
replaced; to check from nothing, first create empty `.mypy_cache/linux`,
`.mypy_cache/darwin` and `.mypy_cache/win32` folders.

On agent hosts only, opt in to the main-checkout reminder from the primary
checkout:

```sh
git config --local wgsextract.mainCheckoutGuard true
pixi run pre-commit install --hook-type post-checkout --allow-missing-config
```

The hook warns after Git leaves the primary checkout off `main`; it does not
block the checkout. It skips file-only checkouts, linked worktrees, rebases and
bisects. The checked-out revision must contain the hook config and script for
the reminder to run. Ordinary contributor clones can switch branches as usual.

The lint and pre-commit checks also reject new Python process-environment
accesses under `src/` and hard-coded home paths or private hostnames in
tracked text. The allowlists in `scripts/check_env_settings_allowlist.json`
and `scripts/check_machine_paths_allowlist.json` count occurrences by file
and access or matched literal. Lower or remove stale entries when the code
changes; don't regenerate them to admit new settings or workstation details.
Use `config.toml`, flags and portable path placeholders instead. Machine-path
exceptions cover synthetic fixtures, docs examples and fixed test/container
accounts. On commit, the machine-path check reads changed files and reports
stale allowances for deleted paths. It scans all tracked text if the checker
or its allowlist changes, and during `pixi run lint` and CI.

Start external tools with `run_command`, `popen` or `run_pipeline` from
`core/utils.py`, or with `launch_program`, `managed_process` or `run_captured`
from `core/process_registry.py`. They check a tool's architecture on Windows
ARM64; a direct `subprocess` call doesn't. `tests/test_tool_launch_guard.py`
fails for a direct call that isn't in its `ALLOWED` list with a reason.

### Full checks on Windows

The setup smoke tests need only the native tools above. The full developer
suite also runs shell-script checks and OpenSSH signing round trips. Use Git
for Windows' shell and OpenSSH in this repository's PowerShell session:

```powershell
$gitRoot = Join-Path $env:ProgramFiles 'Git' # adjust for a custom Git installation
$env:PATH = "$gitRoot\bin;$gitRoot\usr\bin;$env:PATH"
pixi install --locked -e gatk
pixi run test -n auto --dist loadgroup --basetemp=out/pytest-tmp
pixi run test-e2e-fake --basetemp=out/e2e-tmp
just lint
just typecheck
```

This changes only the current shell and its children, not the user or system
PATH. Close it when finished: Git's `usr\bin` also puts Unix `find`, `sort`
and `link` ahead of the Windows commands with those names. The inbox OpenSSH
can hang when signing files; WGS Extract bounds that wait at 60 seconds and
reports which executable failed. Git for Windows' OpenSSH avoids that hang.
The native Windows GATK kernel tests require the optional locked `gatk`
environment even though the initial smoke tests do not.

For GUI unit and quality checks, finish the GUI setup before running individual
Next UI commands. The Classic build generates the shared server contracts used
by Next UI's lint and type checks. Run `just gui-test` and `just gui-lint` from
the contributor shell; `npm --prefix gui/next run typecheck` alone in a fresh
checkout has no generated contracts yet. GUI setup details are in
[the desktop developer guide](../gui/devdocs/developer_setup.md).

The Next UI checks out with LF endings even when Git's `core.autocrlf` is true,
matching its formatter without a global Git configuration change. Native
Windows batch files continue to use CRLF.

### Pixi environments

Optional tools live in separate environments. From a source checkout or the
installed `wgsextract-cli/app/`, run
`pixi install --locked -e <environment>` explicitly before use.
Feature commands never install dependencies: missing tools name the exact
install command, including the app manifest path so it works from any directory.
Installed tools outside PATH launch with `pixi run --no-install -e <environment>`.
You may also run a whole command inside its installed environment.

| Environment | Used for |
| :--- | :--- |
| `default` | Standard commands |
| `delly` | Structural-variant and CNV calling (`call sv`, `call cnv`) and `tests/test_structural.py` / `test_35_vcf_cnv_chrm`; Linux/macOS |
| `pacbio` | pbmm2/pbsv on Linux x64; Sniffles on Linux (x64/ARM64) and macOS; `pixi run -e pacbio wgsextract call sv --pacbio` |
| `vep-rs` | Default `annotate vep` / `data get vep`, all platforms; [engines](vep-engines.md) |
| `vep` | `annotate vep --engine ensembl`, not native Windows |
| `cyrius`, `smn`, `t1k`, `expansionhunter`, `longtr`, `strkit` | CYP2D6, SMN, HLA and repeat typing, Linux/macOS; [requirements/licences](variants.md#pharmacogenomics-and-repeat-typing) |
| `pharmcat` | PharmCAT Python/Java/bcftools runtime, including Linux ARM64 |
| `modkit` | Methylation pileup, Linux/macOS |
| `verifybamid2` | Contamination QC, Linux/macOS |
| `parquet` | pyarrow for `--format parquet`, e.g. `pixi run -e parquet wgsextract vcf export ... --format parquet`; no Windows ARM64; [details](parquet.md) |
| `dev` | pytest, Ruff, mypy, Node.js, uv, Go (`>= 1.27.0`, `go-nocgo` for `wgsextractd`); automatically selected by development tasks |

Other optional environments are documented with their features:
[hardware](hardware.md), [ONT](ont.md), [MultiQC](interop.md#multiqc),
[relatedness](relate.md), [imputation](imputation.md) and [ACMG](acmg.md).
Cyrius permits noncommercial use only, no distribution/modification, and
is not bundled.

On macOS, `bio-tools` environments and the separate `pharmcat` environment
use Apple's Accelerate BLAS so `bcftools` does not load LLVM OpenMP through
GSL. Before starting workers, pytest removes only current-user, unwritten
OpenMP registration files whose PID is absent. For other tools and manual
cleanup, see [OpenMP troubleshooting](installation.md#macos-openmp-error-15-with-unknown-library).

### Benchmarking on macOS

Setup creates `.metadata_never_index` in `out/`, `scratch/` and `tmp/`
(safe to rerun). For existing indexed trees, also add those folders or the
repository to **System Settings → Spotlight → Search Privacy**. Keep heavy
benchmark inputs and outputs out of Photos libraries and Spotlight-indexed
folders. Check volume indexing with `mdutil -s /` and thermal pressure with
`pmset -g therm` before timing; wait for indexing and throttling to settle.

### Coordinate liftover dependency

The CLI pins `pyliftover==0.4.1` for local microarray and chrY point
projections. CrossMap 0.7.4 agreed on individual placements in a synthetic
forward/reverse chain comparison, including block edges and gaps. It did not
preserve the hit order for overlapping chains (it does not report chain
scores), and returned `None` for both an unknown contig and a known contig in
a gap. The chrY mapper uses that distinction to accept a chain whose first
block starts after base 1, and inspects chain headers to validate the build
lengths. The bcftools liftover plugin transforms VCF records against
reference FASTAs; it is not a drop-in for raw chip or chrY point lookups.
Keep the pin until a replacement preserves those behaviors and passes the
microarray and chrY output regressions.

### Long-run benchmark drivers

Use `scripts.longrun.LongRun` from a driver in `scratch/`. It needs Python
3.10+ on Linux (including WSL) or macOS, and can run scripts with macOS's
stock Bash. It does not need `/usr/bin/time`. Put each run in its own
gitignored `out/` directory on an SSD.

For example, from the checkout root, run `python -m scratch.bench slice`
before `python -m scratch.bench full`. In `scratch/bench.py`:

```python
import argparse
from pathlib import Path

from scripts.longrun import LongRun

parser = argparse.ArgumentParser()
parser.add_argument("mode", choices=("slice", "full"))
mode = parser.parse_args().mode
out = Path("out/bench")
root = out / mode
with LongRun(root, name="bench-123", target="wgsextract-cli") as run:
    reference = Path("out/shared/reference.dict")
    pin = Path("scratch/reference.dict.sha256").read_text().strip()
    run.check_sha256(reference, pin)
    run.check_reference(Path("out/shared/reads.cram"), reference, dictionary=True)
    if mode == "full":
        run.require_slice(out / "slice")
    run.stage(mode, ["bash", "scratch/benchmark.sh", mode, str(root)])
```

- **Check inputs before staging or resuming.** Use a SHA-256 from a
  trusted source, not a pin computed from the just-downloaded file.
  `check_reference` uses `samtools view -H` on a local CRAM and checks
  every `@SQ` name and M5. Pass a pinned `samtools dict` file to verify
  before staging a large FASTA, or pass a local FASTA without
  `dictionary=True` to generate the dictionary in place. Still verify
  that the FASTA you actually use matches the pin. For remote sources,
  opt in explicitly and check the source version or checksum in the
  driver; the helper never fetches inputs.
- **Size first.** Have the slice command run the same workflow on 1–2%
  of the data. Review `slice/metrics.json` for wall time and peak RSS
  before estimating the full run; measure peak temp disk and output
  size in the benchmark itself. `peak_rss_kib` is the OS-reported
  high-water mark of the largest process; on Linux it is never below the
  driver's own peak, so don't use it for small stages.
  `peak_tree_rss_kib` is the sampled total of the stage's processes; it
  counts shared pages more than once, can miss short peaks and does not
  see containers. Record slice measurements and full-run estimates on
  the issue.
- **Check the lease before it queues.** An oversized request can wait
  for hours on an idle host. This prints the size to request, or refuses
  one more than 1.5 times the slice's peak and suggests a smaller one:

  ```bash
  mem=$(python -m scripts.longrun size out/bench/slice --mem 6G) &&
    agent-coord run --label "bench full" --cores 4 --mem "$mem" -- \
      python -m scratch.bench full
  ```

  Omit `--mem` to get a suggestion with 25% headroom. If the full run
  needs more memory than the slice, pass `--memory-scale` (for example
  `2`); change the limit with `--max-factor`. `require_slice` repeats
  the check with its `memory_scale` and `max_factor` arguments. It
  refuses a `lease_mib` you pass, but only alerts about a lease that
  `agent-coord run` has already granted, because refusing that would
  waste the wait. Slices recorded without `peak_tree_rss_kib` must be
  rerun to size a lease.
- **Reserve resources and exercise the alert.** Launch heavy work with
  `agent-coord run` and size the lease from the slice. For timed comparisons
  use a [named benchmark lock](#timing-leases). If the driver
  has already started outside a lease and needs registering, call
  `run.hold("--cores", "2", "--mem", "4G")` inside the context; it
  registers `driver.pid` with the coordinator but does not cap or
  queue the job. On the target host, smoke-test both a valid run and
  an intentional missing input. The exit alert names the driver,
  host, step, exit code and log. If `agent-coord` cannot send, check
  the launcher's stderr. Keep an external watcher for power loss or
  `SIGKILL`, which cannot send an exit alert.
- **Act on `ATTENTION` alerts.** The run continues, but needs a look.
  On Linux the driver reads the memory pressure of the stage's cgroup
  and alerts after ten minutes with every task stalled on memory at
  least 20% of the time, naming how full the memory cap is. On macOS it
  alerts after ten minutes of swapping at 10 MiB/s or more across the
  whole Mac, which another program may be causing. Alerts repeat hourly
  while the problem lasts.
- **Keep the host awake.** The driver blocks automatic sleep until it
  exits, using `caffeinate` on macOS, `systemd-inhibit` on Linux and
  `SetThreadExecutionState` through PowerShell under WSL. `driver.log`
  records what is blocked, or that nothing is. This does not stop a
  shutdown, a forced suspend or every lid-close sleep, and it can drain
  a battery: plug laptops in, leave the lid open and install pending
  updates that need a restart first.
- **Resume deliberately.** Use foreground stage commands that validate
  their outputs before returning zero and can retry after partial
  writes. For power-loss recovery, have each command sync its outputs
  and their directories before returning. The helper appends `stage.log`
  and syncs `metrics.json` before atomically publishing and syncing
  `PASS`. The driver updates `handoff.md` for the watcher and holds
  an OS lock on the run directory. Rerun the same driver in the same
  directory to skip passed stages. Use a new directory if inputs,
  commands or parameters change; a `PASS` marker does not fingerprint
  them or revalidate outputs.

## Make a change

```bash
git switch -c my-change
# edit code
just run inspect --input sample.bam   # try the CLI from this checkout
just test -n auto --dist loadgroup tests/test_my_area.py  # focused parallel tests
just check                            # format, lint, typecheck, diff-selected tests (-n logical)
just preflight                        # a committed branch's likely CI failures (docs/ci_routing.md#batch-preflight)
just ci                               # read-only CI checks + parallel tests (-n logical) + fake e2e
git commit -am "Describe the change"
gh pr create --fill
```

`just` lists every recipe. Each wraps a `pixi run` task, so `pixi run test -n auto --dist loadgroup` and `pixi run test-ci` work without `just`. Avoid running the full suite serially with plain `pixi run test`; pass `-n auto --dist loadgroup` (or select only diff-affected files with `python scripts/ci_changes.py --base origin/main --head HEAD --print-tests`).

Use `encoding="utf-8"` for project text files and text subprocess pipes. If an
external format specifies a different encoding, use that encoding and document
why. Keep binary streams in binary mode. Ruff's `PLW1514` checks text file opens
for an explicit encoding.

### Refreshing lineage trees

Check the shipped haplogroup tree pins quarterly and before each minor release.
The read-only check lists pins offline by default. `--online` requests public
metadata from GitHub and Zenodo; it sends no sample data and downloads no tree archives.
Review each `update available` line. A failed upstream check exits nonzero and
does not mean the pin is current.

```sh
pixi run --locked -e dev python -m scripts.check_lineage_trees --online
```

1. **Review the sources and terms.** Use only the committed, versioned YFull
   YTree bulk export (CC BY 4.0) and a fresh public YBrowse `snps_hg38.csv`
   snapshot (CC BY-SA, version not stated, Thomas Krahn YSEQ). Verify the
   snapshot is nonempty and record its retrieval date and SHA-256. If the
   source is empty or unavailable, an older verified snapshot can exercise the
   process locally, but does not qualify the refresh for publication. Keep the
   tree and YBrowse modules separate, with their notices and snapshot.
   The export currently lacks the alleles and coordinates needed to add
   T2T-only markers directly; the builder still lifts positions from GRCh38.
   The shipped TheYtree Y-DNA v0.0.26 snapshot is CC BY 4.0
   ([#584](https://github.com/WGSExtract/wgsextract-cli/issues/584),
   [#2772](https://github.com/WGSExtract/wgsextract-cli/issues/2772)).
   The checker looks at its Zenodo record metadata, without assuming an
   attachment name is a version or that the licence covers live site data.
   TheYtree is check-only here: review the exact version, its bulk export
   and its terms before staging any newer snapshot. Do not fetch
   login-gated or unlicensed data.
2. **Stage Y-DNA.** Download the currently pinned tree and positions archives, check out the
   reported revision in a YFullTeam/YTree clone, and point the builder at the
   reference bootstrap chains, indexed reference FASTAs and Yleaf major
   tables. Keep the inputs until review. For a rebuild of a shipped tree
   version, choose the next unused `--release` number.

   ```sh
   pixi run --locked -e dev python -m scripts.refresh_lineage_trees yfull \
       --version "$version" --previous "$pinned_tree_archive" \
       --previous-positions "$pinned_positions_archive" \
       --ytree "$ytree_checkout" --ybrowse "$snapshot_csv" --ybrowse-date "$retrieved" \
       --chains "$reference_library" --major-tables "$major_tables" \
       --ref-hg38 "$grch38_fasta" --ref-hg19 "$hg19_fasta" --ref-t2t "$chm13_fasta" \
       --output out/lineage-refresh/yfull
   ```

   To fetch the tree and previous archives during staging, replace `--ytree`,
   `--previous` and `--previous-positions` with:

   ```sh
   --online --ytree-revision "$tree_commit" --ytree-sha256 "$tree_zip_sha256" \
       --license-sha256 "$licence_sha256" --ybrowse-sha256 "$snapshot_sha256"
   ```

   Use the full commit that last changed `ytree/tree_<version>.zip` at the
   reported upstream revision, not the tip of a moving branch. Review and
   hash the committed ZIP and `LICENSE.md` at that commit. The YBrowse CSV
   stays a local input: record the hash and date when obtaining the reviewed
   snapshot. If the upstream CSV is empty, there is no fresh input to stage.

   The script checks both previous archives against their shipped pins and
   rejects a drop greater than 10% in resolved positions (one per matched SNP
   group before reference filters) or final markers on any build. Investigate
   the snapshot, chains and references before using `--max-marker-drop-percent`
   for an explained drop. The script runs `build_yfull_tree.py` twice and
   compares SHA-256 and size for every output. The new folder contains
   `release/`, candidate `trees.json` and `rights.json`, and `review.json`
   with marker-count and haplogroup-count deltas. Review
   reference polarity in the positions build report and verify
   `release/SHA256SUMS` from inside `release/`.
3. **Stage mtDNA.** PhyloTree 17, its Forensic Update, FamilyTreeDNA Mitotree
   and YFull MTree use upstream Haplogrep ZIPs directly. Review the upstream
   terms at the release tag (`LICENSE`, or `LICENSE.md` for YFull MTree),
   including PhyloTree's bundled annotations. Record the SHA-256 of the
   raw licence file you reviewed. Fetch the exact tagged ZIP and its
   published SHA-256, plus the previous pinned ZIP:

   ```sh
   pixi run --locked -e dev python -m scripts.refresh_lineage_trees mitotree-rcrs \
       --online --version "$version" --license-sha256 "$licence_sha256" \
       --output out/lineage-refresh/mitotree
   ```

   Online staging downloads only public data, sends no sample data, and
   stops if the release is missing a digest or the licence bytes do not
   match the reviewed hash. It saves the verified licence in `inputs/` and
   records its exact URL and hash in `review.json`. For offline staging,
   replace `--online` and `--license-sha256` with `--previous "$pinned_zip"
   --archive "$upstream_zip" --sha256 "$upstream_sha256"` after reviewing the
   terms and downloading both ZIPs yourself.

   The script records member checksums and writes a candidate
   `haplogrep_trees.json` that points directly to upstream. Both tree
   reports show added and removed haplogroups, changes to their parents or
   branch markers, and possible renames. A rename candidate is a removed
   and added label sharing the same parent and a nonempty marker set
   unique under that parent in each version (GRCh38 positions and alleles
   for Y-DNA, defining variants for mtDNA). These are leads for review,
   not confirmed identities; they still count as both additions and removals.
   The local ZIP is a byte-for-byte copy for testing; do
   not rebuild or rehost it. Mitotree is CC BY-NC-ND 4.0: non-commercial use
   only, attribution required, no sharing of adapted material. Retain the
   existing notice. Do not add mitoLEAF or any other tree without established
   permission and a licensed bulk release. If several trees changed, combine
   only their reviewed entries into one manifest; each staged manifest starts
   from the shipped pins.
4. **Compare calls before changing pins.** Use the same small public or
   synthetic male-reference and mtDNA specimens with the old and staged
   modules in separate reference libraries. Compare haplogroup, supporting
   markers or variants, confidence scores and call time. Explain changed
   calls against the tree and marker diffs, then repeat with realistic
   reference samples before shipping. Keep the evidence and SHA-256
   inventories under `out/`; include a release-note fragment for changed
   shipped data.
5. **Get owner approval.** Submit the input revisions and licences, both
   verification reports, sample comparisons, the candidate pin and rights diffs, and
   the Y-DNA tag and asset names with their hashes. Only the owner may
   publish the Y-DNA release assets. Verify the published bytes against the
   candidate pins before copying the manifests into the checkout. Update
   `src/wgsextract_cli/assets/resource_terms/rights.json` with the staged YFull source, licence
   URL and attribution, and check the YBrowse attribution. mtDNA
   updates change pins only. If staging fails, use a new output directory
   after fixing the input; neither script writes shipped files.

### Checks and test data

Developer tasks select `dev` automatically:

| Task | What it runs |
| :--- | :--- |
| `pixi run test` | Unit/integration tests, excluding end-to-end suites (pass `-n auto --dist loadgroup` for full runs) |
| `pixi run test-ci` | Parallel tests (`-n logical --dist loadgroup`), timings/JUnit and scratch under `out/` |
| `pixi run smoke-test` | CLI smoke; `smoke-test-full` adds full-genome/pet tests |
| `pixi run test-e2e` | Real-data end-to-end suites |
| `pixi run test-e2e-fake` | Generated-data end-to-end (`pytest --fake-data`), also CI on Linux/macOS/Windows |
| `pixi run test-remote` | Weekly live download availability, SpliceAI format and HG00096 kit/Omni concordance |
| `pixi run lint` | Ruff, site-source and GitHub Actions validation |
| `pixi run format` | `ruff format .` |
| `pixi run typecheck` | Strict mypy on `src/wgsextract_cli`, `scripts` and the staged shared-fake list, checked for each supported platform |
| `pixi run site-build` | Rebuild [site](site_generation.md) |
| `pixi run benchmark-dataset` | Rebuild release-backed mini-genome |
| `pixi run stats` | Statistics; install [cloc](https://github.com/AlDanial/cloc) separately |
| `pixi run clean` | Remove `out/` and `tmp/`, including their contents |

Use `pixi run clean --dry-run` to preview cleanup. Explicit targets must be
`out/`, `tmp/` or directories inside them, relative to the repository root
(or absolute paths to those directories). For example, `pixi run clean out/foo tmp`
removes `out/foo/` and all of `tmp/`. The `out/` and `tmp/` folders themselves
are allowed targets and are removed with their contents. All explicit targets
are checked before anything is deleted, including with `--dry-run`. Paths that
resolve elsewhere through `..` or symlinks are refused with a nonzero exit;
`src/`, the repository root and directories outside the repository are not
cleanup targets. With no targets, cleanup still removes `out/` and `tmp/`.

With [just](https://github.com/casey/just), `just run <args>` runs the CLI.
`just test`, `lint`, `fmt` and `typecheck` are aliases; `just check` runs
formatting, lint, typecheck and diff-selected tests (`-n logical --dist loadgroup`);
`just ci` runs lint/type checks, parallel tests (`-n logical --dist loadgroup`)
and generated small/full-genome integration without formatting,
keeping pytest scratch under `out/`. `just check` uses the normal affected-test
selector against the merge base with `origin/main`, including staged, unstaged
and untracked files. Unknown inputs retain the full-suite fallback; an empty
selection does not launch pytest. `test-ci` uses at most one worker per logical
CPU, bounded by available memory and by other work on the machine, with
`loadgroup` scheduling for both local
selections and hosted runs. The same rules cover `-n auto`, `-n logical`,
`just check`, `just ci` and certification. Certification defaults to at most four
workers, chosen on the execution host (older remote workers retain their prior
four-worker default). Explicit `-n N`, a `PYTEST_XDIST_AUTO_NUM_WORKERS` set by hand and
certification `--workers N` remain overrides; an estimate exceeding available memory prints a
warning rather than changing the requested count. Pytest's explicit numeric
`-n`/`--numprocesses` and `--maxprocesses` options take precedence, followed by
certification `--workers`, the xdist environment override, then the automatic rules.
The actual selected count is recorded in the hashed certification log.

On a busy machine, automatic counts for pytest, desktop unit tests and local
desktop Cargo builds are limited when the command starts. They get the free CPUs
or a fair share given the load average, whichever is more: with every one of 10
CPUs in use, that is five workers at load 10, three at load 23 and two once the
load passes 30. Two is the floor, though memory or CPU count can still allow
only one. The command prints the reduction. CPU use is measured over at least
half a second, because the load average trails by about a minute. A resource
lease has already reserved its cores, so its count depends on the lease and
memory, not on load. GitHub Actions jobs skip the load check.

The resource coordinator exports `PYTEST_XDIST_AUTO_NUM_WORKERS` from `--cores`
and the leased memory as `COMPUTE_LEASE_MEM`. Pytest, local and remote
certification (still at most four workers) and the desktop unit tests
apply the memory rule to that lease, on every platform: four cores and 4 GiB
start two or three pytest workers (Linux and Windows can deduct what the job
already uses),
four cores and 2 GiB start one. An environment count
that differs from the leased cores was set by hand and is kept.

### Development on 16 GB

Leave about 8–10 GB available and run the commands below one at a time; no worker
tuning is needed. Automatic pytest counts reserve 1 GiB per worker plus 1 GiB
for shared imports, the controller and transient children. The Python probe
includes Linux cgroup v2 limits and Windows shared system and Job Object
commit headroom; it does not inspect cgroup v1 limits. Desktop unit tests use
one Node helper for both UIs, with 0.75 GiB
per worker plus 1 GiB reserved; explicit `--test-concurrency` still wins. On
macOS a bounded `vm_stat` probe counts free, inactive and speculative pages;
if unavailable, Node keeps its previous core-based default. Linux retains the
host MemAvailable bound and reclaimable v2 headroom when readable; otherwise
it retains the smaller native/host estimate, including native v1 allowances.
Both runners print the chosen count. Hosted CI pins its prior counts explicitly:
pytest 4 on Linux/Windows/ARM and 3 on macOS (including four-worker
Ubuntu/Windows queue smoke and Ubuntu Pixi refresh), Node unit tests 3 on Linux/Windows
and 2 on macOS. Browser scripts keep their existing one-worker (or two-worker
`:fast`) settings.

Native desktop builds and dev launches use the same host and lease probe as the
desktop unit tests to choose a default for Cargo. They allow 1 GiB per build job
plus 1 GiB of headroom. A `CARGO_BUILD_JOBS` count equal to the leased cores is
treated as the coordinator's default and reduced if needed. A different count,
a Cargo `build.jobs` setting, or a parent jobserver takes precedence.

On an 18-core Linux ARM64 laptop with 16 GB installed, development commands ran
in 2–5 GiB resource leases. The Linux peak below is sampled cgroup anonymous
and shared memory, not file cache. No swap was charged to these runs.

| Command | Peak memory | Wall time |
| :--- | :--- | :--- |
| `make -C gui setup`, tools and download caches present | 0.33 GiB | 7 s |
| `pixi run lint` | 0.10 GiB | 5 s |
| `pixi run typecheck`, cold mypy cache | 2.14 GiB | 12 s |
| `pixi run test-ci`, three automatic workers | 3.21 GiB | 9 min 44 s |
| `pixi run test-ci --ci-shard=0/2`, two automatic workers | 2.03 GiB | 9 min 12 s |
| `pixi run test-ci --ci-shard=1/2`, two automatic workers | 2.19 GiB | 8 min 16 s |
| `go test ./...` from `daemon/`, cold build cache | 1.38 GiB | 35 s |
| Web UI build (`npm --prefix gui/app run build` then `build:next`) | 0.68 GiB | 9 s |
| `make -C gui lint` | 1.66 GiB | 3 min 5 s |
| `make -C gui test`, incomplete | 1.88 GiB | 1 min 13 s |
| `npm --prefix gui/next run test:browser`, 735 passed | 1.04 GiB | 10 min 34 s |

The full fast test selection and the two shards counted together each gave
19,455 passes, 551 existing skips and one failure unrelated to memory. Pixi
0.87.0 omitted the Linux ARM64 entry from the empty environment in the
offline-launcher test's lockfile. The GUI unit command passed all 800 Next
tests but stopped in the Classic suite: one test could not find a compiled
module and another reached its watchdog deadline before its fixture started.
The launcher test now locks a package from a local channel. Classic builds
the development-only module in a test fixture and advances the watchdog
test clock only after the child reaches the intended hang.

The cold Rust stage of the native desktop build peaked at 2.35–2.48 GiB with
the six jobs supplied by a 6-core, 5 GiB lease. The memory-aware default chose
three jobs in the same lease and peaked at 1.60 GiB. The Rust stage took
90–106 s in the six-job runs and 154 s in the three-job run. Each produced a
native Linux ARM64 executable.

Measured on a 16 GB Apple silicon Mac with 12 cores and about 9 GB available.
Nothing was swapped out, and about 6 GB stayed available throughout:

| Command | Peak memory | Wall time |
| :--- | :--- | :--- |
| `pixi install --locked -e dev`, empty cache | 0.5 GiB | 16 s |
| Both `npm ci --ignore-scripts` installs, empty cache | 0.2 GiB | 5 s |
| `pixi run lint` | 0.1 GiB | 5 s |
| `pixi run typecheck`, no mypy cache | 2.1 GiB | 9 s |
| `pixi run test-ci`, eight workers (automatic) | 5.5 GiB | 4 min 10 s |
| `pixi run test-ci`, six workers | 3.9 GiB | 5 min 15 s |
| `pixi run test-ci`, two workers | 2.1 GiB | 11 min 45 s |
| `go test ./...` from `daemon/` | 0.9 GiB | 30 s |
| Web UI build (`npm --prefix gui/app run build` then `build:next`) | 0.9 GiB | 4 s |
| Native desktop build (`npm --prefix gui/app run tauri:build`), no earlier build | 2.7 GiB | 39 s |
| Next unit tests (`npm --prefix gui/next test`), ten workers (automatic) | 3.4 GiB | 13 s |
| Classic unit tests (`npm --prefix gui/app test`) | 0.8 GiB | 8 s |
| `npm --prefix gui/next run test:browser` | 1.6 GiB | 6 min 30 s |

Peaks are the sampled sum of each process's own memory. On a 16 GB Linux ARM64
laptop two workers finished the suite inside a 4 GiB cap in about 10 min, with
2.4 GiB of program memory, and one worker inside 2 GiB in 28 min. A Linux x64
computer limited to four cores took 37 s for
the type checks, 46 s for the Go tests and about 5 min for the native build, with
similar peaks. Downloads and cold compiler caches add time.

**Apple silicon recheck (2026-12-29 UTC).** At commit `d9b02e4baf`, a 16 GB,
12-core Mac running macOS 27.3.1 completed the following commands one at a time.
Each used a 10-core, 6 GiB resource lease, starting with about 9 GiB available.
These are automatic counts within the lease, not unrestricted host defaults.
Dependencies and download caches were present; the desktop target had not yet
been built in this checkout.

| Command | Sampled process-tree peak | Wall time | Result |
| :--- | :--- | :--- | :--- |
| `pixi run --locked test-ci` | 4.04 GiB | 360 s | 5 automatic workers; 21,405 passed, 717 skipped |
| `go test ./...` from `daemon/`, inside the locked dev environment | 0.80 GiB | 34 s | All packages passed |
| `make -C gui build-tauri` | 1.50 GiB | 47 s | 5 automatic Cargo jobs; native app built |
| `make -C gui test` | 2.17 GiB | 72 s | 6 automatic Node workers; both UIs and Python tooling passed |
| `npm --prefix gui/next run test:browser` | 1.26 GiB | 399 s | 758 passed |
| `pixi run --locked --no-install -e dev python scripts/ci_preflight.py --base HEAD^` | 2.88 GiB | 712 s | 26 steps passed |

Preflight compared that commit with its parent to exercise the 416-file batch;
its memory and time depend on the diff. The Go command needs the locked Python
on `PATH` as well as Go: from the root, use
`pixi run --locked --no-install -e dev bash -c 'cd daemon && go test ./...'`.
An earlier measurement with only the Go executable from Pixi failed because
system Python lacked dependencies; it is not included as a passing result.

Peaks above come from `agent-coord history --peaks`; wall times come from
`/usr/bin/time -l`. Its maximum resident set size is a per-process high-water
mark, not the simultaneous process-tree peak. Host swap-in, swap-out and
page-out counters did not increase during any measured command; 7.38 MiB of
pre-existing swap stayed unchanged. No command was stopped for memory, and none
approached a 10–12 GiB development budget. No further concurrency or test changes
were needed, so there is no new before/after optimization comparison. These runs
do not qualify unrestricted defaults, concurrent workflows or Windows ARM64.

**Windows ARM64 candidate measurements (2026-12-24).** These are development
command measurements, not installer proof or a full 16 GB qualification.
A 16 GB Windows 11 ARM64 computer ran each command separately under an exclusive
8-core, 5 GiB resource lease. Successful runs started with 9.0–9.6 GiB of free
RAM; at least 7.2 GiB remained available. Tools and download caches were already
present; GUI precheck had created the uv environment before GUI setup. This is
not a cold setup measurement. Node 26.15.1 was native ARM64. Pixi 0.82.0 selected
its win-64 fallback, so the type check used **x64 emulation**, not native Python.

| Successful command | Peak working set | Peak private commit | Wall time | Checks completed |
| :--- | :--- | :--- | :--- | :--- |
| `pixi run --locked --no-install typecheck` | 2.33 GiB | 2.25 GiB | 30.2 s | All three platform checks passed (1,314 / 1,314 / 1,311 source files) |
| GUI setup (`gui/scripts/dev_setup.ps1`) | 0.48 GiB | 0.46 GiB | 15.1 s | Dependencies installed; GitHelper HTTP smoke passed |
| `npm --prefix gui/app run build` | 0.29 GiB | 0.30 GiB | 1.5 s | Build passed |
| `npm --prefix gui/app run build:next` | 0.86 GiB | 0.93 GiB | 8.4 s | Build passed |
| `npm --prefix gui/app test` | 1.01 GiB | 0.86 GiB | 31.9 s | 5 automatic workers; 557 passed, 9 skipped, 566 total |
| `npm --prefix gui/next test` | 2.23 GiB | 2.20 GiB | 30.9 s | 5 automatic workers; 798 passed, 1 skipped, 799 total |
| `npx playwright install chromium` from `gui/next/` | 0.41 GiB | 0.41 GiB | 9.3 s | Browser installation passed |
| `npm --prefix gui/next run test:browser` | 2.07 GiB | 1.70 GiB | 12 min 41 s | 1 worker; 734 passed, none skipped |

Windows peaks are simultaneous sums over the command's process tree, sampled
about every 100 ms. Working set can count shared pages more than once; private
commit is not resident RAM. Short-lived peaks can be missed. These measurements
do not establish that no paging occurred. Test counts include the suites'
existing skips; no exclusions, worker overrides or longer timeouts were added.
No automatic-worker memory overcommit was observed, but the failed fast-suite
run cannot qualify its worker count.

The following commands still lack successful Windows measurements; their failed
runs' memory and time are deliberately not reported as command requirements:

| Command | Remaining gap |
| :--- | :--- |
| CLI setup (`scripts/dev_setup.ps1`) | Installs the win-64 fallback, then tools check rejects Prism-emulated Python on native ARM64. Smoke tests were not reached. |
| `go test -json ./...` from `daemon/` | 814 top-level tests passed, 5 failed, 44 skipped. Failures included unsupported emulated Python, missing Python dependencies in the measurement environment, and a config-file access error on the unchanged main revision. |
| `npm --prefix gui/app run tauri:build` | The ARM64 `ring` build could not find `clang`; the native desktop build did not finish. |
| `pixi run --locked --no-install test-ci` | 3 automatic workers; 12,070 passed, 3,415 failed, 2,284 errors, 2,205 skipped. The unsupported emulated Python/toolchain caused widespread failures, including a mismatch between x64 Node and ARM64 TypeScript packages. Its timing was also discarded after external process activity was detected. |

Native ARM64 CLI setup and a passing fast suite, a complete Go test run, the
native desktop build, and Windows x64 remain unqualified. A normal desktop-use
session still needs measurement; an exclusive development run is not a substitute.

A pytest worker stays alive for the whole suite, so whatever a test module
keeps stays with it. `tests/conftest.py` empties the memo functions a finished
test module defines, its dictionaries made with `module_cache(__name__)`, and the
product's largest reference data. Keep other large data in fixtures, and run
whole-repository syntax scans or mypy with `tests.bounded_child.run_child`, which
stops a hung child before the test deadline: memory they free
in the worker is often too fragmented to return to the system.

PR/main CI is bounded and cancels superseded runs. A separate lint-only
environment runs Ruff, workflows and strict mypy without reference downloads;
genomic jobs cache public hs38. A CI policy test keeps the mypy exemption
baseline for `wgsextract_cli.core` empty: don't add overrides that match it
or relax the global strict configuration in `pyproject.toml`.
Shared-fake typing starts with ten leaf/helper modules explicitly listed in
`[tool.mypy].files`; their imported helpers are checked too. The remaining
orchestration fakes currently expose 31 errors across nine test/helper modules
when all of `tests/fakes` is included (platform-only APIs, implicit re-exports,
and older pysam stubs). Extend the list as those helpers are corrected, without
relaxing strict mode or skipping imported modules.

Ruff infers its Python target from `project.requires-python`. The initial
modernization pass exposed 131 diagnostics across the repository. Import sorting
was corrected; exact-file exemptions stage the remaining 111 modernization
findings without changing runtime code. `scripts/ruff_modernization_baseline.json`
and the tooling policy test require diagnostic counts to match, so new findings
fail and fixes must remove stale counts/exemptions. Do not increase the baseline.

Action updates retain full commit SHAs and
version comments from allow-listed sources, not a duplicate validator SHA
table. See [CI routing](ci_routing.md).

The weekly **Pixi refresh** resolves within manifest pins, restores declared
archive digests and validates the lock candidate with a read-only token.
It force-pushes validated changes to fixed `automation/pixi-refresh` and
opens/updates one PR; no change opens none and closes a superseded PR.
CI waits for maintainer approval (“Approve workflows to run” or the PR-body
command), then runs normal checks. It never auto-merges dependencies.
Numerical-tool updates still need public small/full-genome byte-parity checks.

Real-data tests use pytest options or config:

```bash
pixi run pytest tests/test_smoke_real_basics.py \
  --real-input /data/HG002.cram --real-ref /data/reference/hs38.fa --real-region chr20
```

Options include `--real-input`, `--real-ref`, `--real-vcf`, `--real-region`,
`--real-targets`, `--real-fastq-r1`/`--real-fastq-r2`, `--fake-data` and
`--full-data` (see `tests/conftest.py`). Or set `real_genome_test_path` and
`real_genome_tests_enabled = true` in `[dev]` at the end of config.toml.
`download_cache = true` caches downloads under
`$XDG_CACHE_HOME/wgsextract/downloads` (default `~/.cache/wgsextract/downloads`),
pruned after `download_cache_ttl_seconds` (default one week).
Former top-level settings, including `dev_download_cache` and
`dev_download_cache_ttl_seconds`, now fail with their `[dev]` replacement.

`wgsextract dev fake-data` generates BAM/CRAM/VCF/FASTQ for tests and reports;
see [the command reference](https://wgsextract.github.io/wgsextract-cli/commands/dev-fake-data.html).
The default scaled reference is repetitive: aligning its FASTQ reads can give
MAPQ 0 and no variant calls, so it is not suitable for validating an
align-then-call round trip. For a small round-trip test, use
`tests.htslib_helpers.snp_sample`, which supplies a unique 3 kb reference,
a BAM/CRAM sample and exact SNP truth. Extract FASTQ from its BAM before
aligning, and keep caller filters unchanged.

### Filesystem paths

Use `pathlib.Path`. Shared helpers accept strings/`os.PathLike[str]`
(`core.paths.PathInput`); keep Paths during manipulation, converting at
string-based CLI/config/tool-wrapper/public-return boundaries.
Use `input_stem`/`fasta_prefix` for compound genomic extensions and
`append_suffix` for `.vcf.gz.tbi`/`.cram.crai` sidecars.
`absolute_path` normalizes `..` without following symlinks; `Path.resolve()`
compares real targets. Wrapper commands and samtools `out##idx##index`
arguments stay strings; do not convert native Windows paths to POSIX spelling.

### The desktop app

The WGS Extract desktop app is in `gui/`. It has its own toolchain (uv, Node, Go and Rust) and setup; see [gui/devdocs/developer_setup.md](../gui/devdocs/developer_setup.md). Building the `wgsextractd` daemon (used by `just gui-setup`, the desktop app, GUI dev servers and the `gui-lint` pre-commit hook on `git commit`) requires the Go version declared in `daemon/go.mod` (`>= 1.27.0`). Running `pixi install -e dev` provides Go via `go-nocgo`, and `just gui-setup`, `wgsextractd-bin.mjs` and plain `git commit` automatically fall back to `.pixi/envs/dev` whenever `go` is absent from `PATH` or older than `daemon/go.mod` (no `pixi run -e dev` wrapper needed); a standalone Go install from [go.dev/dl](https://go.dev/dl/) or `WGSEXTRACTD_BIN` also works. From the repository root:

```bash
just gui-setup        # install uv, Node and Rust if missing, and the app's locked dependencies
just gui-run          # build and serve the Web UI in a browser
just gui-web          # open the Web UI with live reload; no Rust build
just gui-tauri        # run the desktop app in dev mode
just gui-ci           # the app's lint and tests, as GUI CI runs them
just gui-package      # build this platform's installers into gui/out/release/tauri
```

Root ruff, mypy and pytest skip `gui/`; changes there run GUI CI instead of the CLI's CI, and changes elsewhere don't run GUI CI.

The daemon's development builds, release builds and regular CI Go tests use
`-trimpath`. From `daemon/`, use `go test -trimpath ./...` and add `-trimpath`
to manual builds so Go can reuse compiled packages across worktrees with
matching inputs. Stack traces still show package paths, file names and line
numbers, not the build machine's checkout path. Tests that read repository
fixtures use the package working directory that `go test` sets. Pass
`-trimpath` on the command line rather than setting it in global `GOFLAGS`:
the red/green replay runs tests on older revisions that can still require
absolute source paths.

When you add or rename a command:

- Give a new top-level command a tier (core, setup or advanced) and a short
  summary in `COMMAND_TIERS` in `src/wgsextract_cli/commands/_registry_metadata.py`.
- Give every runnable command an example and an outputs line in its command
  group's module under `src/wgsextract_cli/commands/_help_catalog/`.
- Register its parser in `src/wgsextract_cli/cli/registration/`, keeping
  execution imports inside handlers. `cli/_lazy.py` defers loading command
  implementations until execution; help must not import scientific libraries.
  Add its required/optional external tools and runtime to `COMMAND_NEEDS` in
  `src/wgsextract_cli/commands/_command_needs.py`.
- Run `pixi run site-build` to preview the automatically generated command
  reference and the cards on the site's CLI page.

The compact help index is not committed. `just regen` and developer setup warm
it, and the first `help --all --json` after `pixi install` also builds it if
needed. Managed installs keep it in the installation's writable cache so
uninstall removes it; other installs use the platform's per-user cache.
The cache expires when the package version or parser and registry sources
change.

`tests/test_help_index.py` checks cache behavior; `tests/test_site_references.py`
builds the site and checks the published references.

Keep command-specific messages with the code that uses them. If registration
and implementation both need the same strings, use the group's lightweight
module under `src/wgsextract_cli/core/command_messages/` or, for strings used
only by the CLI and its runner, `src/wgsextract_cli/commands/_messages/`.

### Benchmark fixture ploidy

The `benchmark` timing workload explicitly calls SNPs, indels and microarray
sites with uniform diploid ploidy for generated data and the `real` mini-genome
archive. Scaled, regional and low-depth fixtures cannot reliably infer sex;
the benchmark is not a karyotype or genotype-accuracy validation. This override
is passed only to those child commands and does not change the sample's
declared/observed sex or weaken normal Unknown-sex refusal. Full-reference
`real-1x`/`real-30x` runs retain build-specific ploidy.

### VCF API specifications

For any typed command, re-export its `Params` from the API group's module
under `src/wgsextract_cli/api/_exports/`. This keeps `api.SomeParams`
available to both Python callers and type checkers.

Public API group modules are import and dispatch facades. Parameter
declarations live in `api/_specs/` or `api/vcf_specs/`; reference declarations
and shared library mechanics live in `api/_specs/ref.py` and
`api/_specs/_ref_library.py`. The former `api/_ref_*` modules are compatibility
shims. Update the responsible specification module when adding fields, and
retain its explicit facade export. Parameter types keep their
physical source modules for introspection; facade aliases keep pre-split
pickle lookups working. Private server read-conversion runners and job
parameters live in `api/_server_reads.py` and `api/_specs/_server_reads.py`;
the former `_server_bam` modules retain import-only pickle exports, not public
command aliases.

The annotation dataset runners for ACMG data, cytobands, GTEx and regulatory
tracks live in `commands/data_resources/`, beside the VEP resources. Keep
`data get`, `check` and `remove` imports there; their former `commands/ref/`
modules hold only import-only pickle lookups. Reference-genome management and
shared reference-library support stay separate. Parameter annotations retain
runtime bindings, and moved functions retain tested former-module lookups.

### Generated references and parallel PRs

Run `just regen` (or `pixi run python scripts/regen.py`) after changing CLI/API
help. It warms the compact discovery cache.
The [site build](site_generation.md) generates the public references and CLI
cards separately; they are not committed.
If a branch still tracks a retired generated reference, `just regen-resolve`
stages its deletion after you resolve source conflicts. In `site_src/cli.md`,
keep the `<!-- command cards -->` placeholder, not the old generated cards.
It also generates the public sample-workspace JSON Schema from the output
types in `core/sample_document.py`. Output types use `TypedDict`, dataclasses and
`Annotated` constraints; `core/output_schema.py` rejects unsupported annotations.
Its supported subset is TypedDict, dataclasses, Literal, Annotated, primitives,
unions, lists and string-keyed dicts; Enum, tuple and Mapping fields are
not yet supported. Dataclasses describe complete `dataclasses.asdict`-style
projections: every field, including nullable/defaulted and `init=False` fields,
is required in the output. `ClassVar`, `InitVar` and `KW_ONLY` pseudo-fields are
excluded before resolving annotations, including postponed Python 3.10 hints.
Real fields resolve in their declaring module and class/MRO namespaces.
Generation never constructs instances or calls default factories, and does not
infer field omission or custom `to_dict` behavior. Use an explicit serialized
model when a custom writer changes the field projection.
For recursive fields on Python 3.10, postpone the whole annotation
(`children: "list[Tree]"`), not only the element (`list["Tree"]`): that version's
`get_type_hints` leaves partial PEP 585 forward references unresolved.
Definition names and extension-key policies are supplied
explicitly to each generation call, never registered globally. Workspace
reads retain unrecognised TOML data in `WorkspaceState`; new fact/override/output
records are written through the typed document models rather than casting
unvalidated loaded data to those types.
Keep these committed: readers,
release archives and freshness tests need them without running Python.

The generators run by `scripts/regen.py` write LF on every platform, and
`.gitattributes` keeps their fully generated files at LF on checkout. The setup
scripts configure the `merge=generated` driver assigned to those files.
For an existing checkout, configure it once:

```bash
git config merge.generated.name "Keep generated references until regeneration"
git config merge.generated.driver true
```

This is an **ours-style placeholder**, not an automatic generator: a merge
driver runs before all source files are merged, so regeneration there could
silently use inconsistent sources. Merge locally with `git merge --no-commit
origin/main`, resolve and stage source conflicts, then run **`just regen-resolve`**
(or `pixi run python scripts/regen.py --resolve`). It regenerates all references
from the combined sources and stages them; it refuses unresolved source
conflicts. Review the diff, run the freshness tests and commit the merge.
The same command resolves generated-file conflicts without the driver installed.
Site command cards share a file with hand-written content, so resolve any
`site_src/cli.md` conflict as a source conflict before regenerating.

GitHub **does not execute custom merge drivers**. If it reports generated-file
conflicts, use the local workflow above and push the resolution; don't choose
one side in GitHub's conflict editor or expect its Update branch button to
regenerate. No freshness checks are bypassed. Re-run regeneration after *every*
merge, even if Git reported no conflicts.

Help-size tests gate each command's JSON (12,000 characters maximum) and the
average (3,000), rather than a global total that every new command changes.
The JSON and text-index totals are reported as test properties, not gates;
the text index's existing per-line width check still catches bloated entries.
The compact discovery index has a separate 60,000-character ceiling and a
20,000-token approximation ceiling (word pieces plus JSON punctuation,
without downloading a tokenizer model). Agents read this index first, then
`wgsextract help <command> --json` for full schemas.

The CLI help document is not the server protocol. HTTP discovery uses
`GET /v1/ops` (summaries) then `GET /v1/ops/{op}` (full Params schema);
MCP `tools/list` must include its protocol-required `inputSchema`. Both use
the same typed Params definitions as per-command CLI help, not the compact
help index, so their invocation schemas remain complete.

Server response envelopes are writer-used TypedDicts in `server/transport.py`.
`scripts/gen_server_contracts.py --check` checks the committed response JSON
Schema bundle and result/report writer types. OpenAPI 3.1 and the GUI transport
types are not committed. CLI developer setup builds OpenAPI under
`out/contracts/` and `just regen` rebuilds both. The GUI build regenerates the
transport declarations from OpenAPI before compiling. Wheel and sdist builds
include the generated JSON under the CLI's schema assets. `wgsextract serve --openapi`
generates the same default document without reading a file. Keep GUI presentation
types and tolerant parsing adapters handwritten: they are not wire documents.
Loaded result/report documents remain opaque in the server spec until their
own writer models drive their public schemas; a schema ID check is not full
document validation. Job projections still omit unset fields and compact
results still omit provenance and empty values.

The three read-only lookup inputs live in `server/lookup_inputs.py`. Their
frozen dataclasses and annotated constraints drive both HTTP/MCP discovery
schemas and request validation, and lookup readers consume the resulting typed
objects. This deliberately supports strings, booleans, integers and string
arrays; unsupported annotations fail closed. Optional `None` defaults represent
omitted fields internally: explicitly supplied JSON null is still rejected.
This input-specific adapter keeps its constructor/omission semantics separate
from the output-schema generator's complete dataclass projections.

The "Start from what you have" paths in both come from `JOURNEYS` in
`registry.py`. To retire a command, don't delete it: add it to `DEPRECATIONS`
there with its replacement and the next minor version as `remove_in`, and add
it under `## Deprecated` in a release-note fragment in
`docs/release-notes/unreleased/` (see its README). A deprecated
command keeps working, warns `deprecated_command` when run, and is listed apart
in the help and docs.

### Merging BuiltinStrings locale tables locally

`just setup` registers a repository-local Git driver for the four flat,
key-sorted tables in `gui/resources/BuiltinStrings`. In an existing Pixi dev
checkout, install the same driver without rerunning setup:

```bash
git config --local merge.builtin-strings.name "Merge BuiltinStrings by key"
git config --local merge.builtin-strings.driver 'pixi run --locked --no-install -e dev python scripts/merge_builtin_strings.py "%O" "%A" "%B"'
```

The driver runs code from the local checkout: use it only in trusted developer
checkouts. Keep one quoted string assignment per line, sorted by key. The
three-way merge keeps independent key changes and their inline comments,
including translation source hashes. If both sides change the same key
differently, the driver writes conflict markers around that key and leaves the
file unmerged. If the layout is unsupported, it leaves the file unmerged
without writing markers. To recreate the file from the index using a text
merge instead, override the driver for this command (this discards any edits
made while resolving the conflict):

```bash
git -c 'merge.builtin-strings.driver=git merge-file -L ours -L base -L theirs "%A" "%O" "%B"' checkout --conflict=merge -- <path>
```

Resolve the key and its translations before staging. Run `just gui-lint` after
resolving locale conflicts; do not refresh hashes to hide stale translations.

GitHub does not run this driver. If GitHub reports a conflict, merge locally
with the driver configured and push the resulting merge commit after review.

### Running state and worker threads

What a running command reads (its result, progress callback, cancel token,
settings, where its tools' stdout goes) is on the `ExecutionContext` in
`core/execution_context.py`, a `ContextVar`, so concurrent library calls keep
apart. Reach it through `current_result()`, `report()`, `checkpoint()` and
`settings` as before. Start worker threads with `context_thread` or
`ContextThreadPoolExecutor`, which run them in the caller's context (a
future's done-callbacks in the context they were added in); ruff rejects a
bare `threading.Thread` or `ThreadPoolExecutor` in command code.

`core/` must not import `api/`, `cli/`, `commands/`, `server/`, or the CLI
entrypoints, even lazily or for type checking. Put shared cancellation and
progress in `core/operation_signals.py`, and keep reusable metrics and evidence
parsing in core. Upper layers own command registration, typed dispatch, and
request errors; pass only the data or policies a core check needs.

### Issue-report package

Issue-report internals live in `core/issue_report/`: `redaction.py` sanitizes
text, `runs.py` loads local run records and discovers sensitive names, and
`environment.py` collects installation diagnostics. The package initializer
assembles reports and fits GitHub links; existing `core.issue_report` and
`api.support` imports remain unchanged.

### Alignment pipeline

The `commands/reads/align.py` command retains orchestration and existing job/helper
imports. Its `alignment/` package separates shared jobs/reference primitives
(`common.py`), native BWA/memory planning (`short_reads.py`), read/reference
preflight (`preparation.py`), Parabricks dispatch (`gpu.py`) and Ultima,
minimap2 and pbmm2 execution (`backends.py`). Existing read-source, read-group,
selection and output helpers remain in the same package.

### Realignment pipeline

The `commands/reads/realign.py` command retains orchestration and existing job/helper
imports. Its `realignment/` package separates job/input qualification and FASTQ
discovery (`preparation.py`), memory/disk/time planning (`resources.py`), journaled
alignment/index publication (`mapping.py`), single-pass/chunked long-read execution
(`long_reads.py`) and extraction/streaming/resumption (`steps.py`). The resumable
workflow bodies remain intact; helper dependencies flow through these layers
without importing the realign facade.

### DeepVariant pipeline

The `call small` DeepVariant backend keeps orchestration and helper imports
in `commands/call/deepvariant.py`. Its `commands/call/deepvariant_pipeline/` package separates model/image
selection (`models.py`), host/postprocess resource planning (`resources.py`) and
resumable stage execution (`stages.py`).

### Command resource estimates

`core/resource_estimates.py` exposes the resource estimate API.
`core/_resource_pipeline.py` resolves shared inputs and groups disk needs by
volume. Alignment and sorting estimates live in `_resource_alignment.py`,
variant caller estimates in `_resource_callers.py`, and conversion estimates
in `conversion_resources.py`. Operation planners return ungrouped disk needs;
staged alignment lists the files that coexist in each phase so the pipeline
can report the peak rather than summing all phases.

### VEP data-resource modules

VEP cache installation and verification live in
`commands/data_resources/vep.py` and `commands/data_resources/vep_rs_cache.py`.
The `commands/data.py` runner and `commands/annotate/vep.py` import these modules
directly; the former implementation modules are import-only pickle lookups.
Keep parameter annotations evaluable at runtime and package initializers
limited to a docstring. Shared reference dataset support remains in
`commands/ref/managed_resources.py`. See the
[internal task-module inventory](internal-command-modules.md) for remaining splits.

### Python import layers

API facades import command implementations inside operation functions, not at
module level. Runners, CLI registration and API facades import parameter types
from the shared specification modules. Keep specifications independent of
runners, including path helpers used by parameter methods. Put help text and
other runner-consumed declarations in a shared module, not a dispatch facade.

## Network access in new features

Keep the CLI predictable for scripts, server jobs and the desktop app. Use
local files and caches by default, including in prerequisite checks and
subprocesses. If public data is missing, name it and point to `--download`
or a dedicated install command. Respect the CLI's network mode in addition
to the operation's own opt-in: `low` requires `--allow-large-download`
for bulk transfers, and `off` blocks outbound operations. A public-data download
opt-in never permits sending sample files, genotypes or variant coordinates
to a server. Ask separately and disclose the data and destination before
the request.

For HTTP transfers, use `core.cancellable_http` for requests or
`ref_library.download_file` for resumable files. HTTP(S) download redirects
cannot downgrade HTTPS, and authorization and cookies stay on their original
origin. The GitHub release checksum lookup also rejects cross-origin redirects;
asset downloads can still follow GitHub's HTTPS CDN redirects. If an expected
checksum cannot be obtained, fail before using the download rather than
retrying without verification.

Use `http_response` as a context manager for HTTP metadata and byte ranges.
It closes the response and uses the running operation's cancellation token.
Keep the caller's network permission checks ahead of any request. Use the
common subprocess helpers (or `restricted_hts_env` for direct HTSlib calls)
so local inputs cannot cause implicit reference lookups over the network.
An HTTP(S) URL passed directly to an HTSlib tool can be opened when network
mode permits bulk reads. Check any separate download consent before launch.

### Network-capable third-party commands

| Tool | Offline analysis boundary |
| --- | --- |
| Ensembl VEP | Pass `--offline` and a validated local `--dir_cache`. Use a private subprocess home and drop inherited `VEP_*` options so neither `vep.ini` nor the environment can silently add a remote annotation. `data get vep` remains the explicit public-data path. `vep-rs` uses only the local cache; WGSE stages public sources for its cache builder. |
| Haplogrep 3 | For classification and version probes, write a private `haplogrep3.yaml` with no repositories. Classification points at the verified local tree; WGSE can fetch a missing tree only with download permission. |
| PharmCAT | The upstream pipeline has no offline switch: it auto-fetches a missing JAR, positions VCF or FASTA. Refuse an incomplete extraction, prepare the local indexed FASTA before launch and run in private staging. `--download` lets WGSE fetch only the verified FASTA archive. |
| MultiQC | Disable MegaQC upload, version checks and AI summary generation. For older releases, pass the equivalent `--cl-config` settings for flags they do not recognize. |
| Dorado and T1K | Dorado has no general offline switch for model-name or modified-base selection; use a local model directory without `--modified-bases` for offline use. T1K's HLA download is a separate `--download` invocation. |
| Pixi, pip, Conda, Nextflow | Analysis uses already-installed Pixi environments (`--no-install --frozen`). Analysis does not launch pip, Conda or Nextflow; dependency installation and bootstrap are separate operations. |
| HTSlib, HTSJDK and local containers | Restrict HTSlib reference lookups to local use; WGSE does not enable HTSJDK's opt-in CRAM downloader. Docker/Podman analyses use `--pull=never` and `--network=none`. |

Tool options are not a host-level network sandbox. Explicit local VEP
`--vep-args` can load custom configuration or executable plugins, and
user-supplied tool wrappers can ignore vendor offline options. Use trusted
local plugins and binaries, or an OS-level restriction when you need to rule
out all egress. A public-data download opt-in still does not authorize
sending sample-derived data.

The desktop app handles the prompts and passes the appropriate CLI flags.
Keep startup requests behind the first-launch choice and the **Network
mode** and **Allow check for updates** settings (**Settings → Setup**). After that choice, distinguish
automatic activity from actions the user explicitly requests. When adding
a network path, test that the default does not try DNS or connect, and
that an allowed request only sends the disclosed data. See the [CLI
privacy guide](privacy.md) and [desktop privacy guide](../gui/docs/privacy.md).

## Write tests

A good test fails when the behaviour a user relies on breaks, and survives a refactor that keeps that behaviour.

Large DeepVariant, native-aligner, realign, personal-report and server/path suites
are divided into focused `test_<family>_<topic>.py` modules.
Their original `test_<family>.py` modules
keep shared helpers and function-scoped fixtures, so existing imports and fixture
behavior remain stable. New integration modules must retain their CI tier.
Imported fixture aliases preserve autouse behavior too: report siblings retain
`served_lists` so their gene-list downloads stay isolated behind the fake network.
Modules using the shared `out/fake_30x` data set
`pytestmark = pytest.mark.shared_fake_data`. The shard planner and loadgroup
scheduler use that marker to keep these modules together, including when
they use the data through an imported fixture.
The standalone `test_server_shared_data.py` guard names its source inputs with
explicit repository-relative paths, so affected-test selection runs it whenever
those consumer modules change.
Its companion `test_server_shared_data_routing.py` checks that selection and runs
when the worker guard changes; both guards stay outside the CI-only test list.

CI routing and workflow-policy tests also have focused landing/required-gate and
readiness/path-filter siblings. Original modules retain shared helper owners;
all siblings stay in the CI-only and documentation selections, so splitting
tests never removes their checks from readiness or certification.

- **Extend a test module and reuse its fixtures first.** Add a test file only for a new feature area.
- **Keep parametrization to about five cases per test.** Use more only when the cases are the scientific contract, such as expected coordinates for each reference build.
- **Assert observable behaviour.** That means:
  - output files and their content
  - exit codes 0/1/2/3
  - the result manifest
  - structured warnings
  - documented CLI and API behaviour
- **Use real tools on tiny data.** Prefer the fake genomes and fixtures with real samtools and bcftools. The helpers live in `tests/htslib_helpers.py` and `tests/smoke_utils.py`. Import tool stand-ins from their specific modules under `tests/fakes/` so changes select only their consumers. For Pixi environments, import the `fake_pixi` fixture from `tests.fakes.pixi` to run a stand-in pixi with fake environments in a temporary folder. For disk-space preflights, `tests/disk_volumes.Volumes` puts folders on fake volumes with a set amount of free space and makes inputs look bigger than they are.
- **Mock only true boundaries:** network, containers, GPU, very slow tools, the OS or platform, and the clock. Don't patch private helpers (`_name`) or the command runner to record what would have run.
- **Assert argv only where the flags are the scientific contract.** For example, a caller's ploidy or a minimum mapping quality. Assert just those flags, with a `# contract: <why>` comment.
- **Check message codes or key facts, not whole prose.** Help text is checked once, by the generated-help and doc tests.
- **Name the bug in each regression test** (`#123` or a short description), and check the symptom the user saw.
- **Keep the PR fast tier small.** Reserve it for regressions that guard security, data correctness, or code changed in roughly the last 30 days. Put other regressions in the nightly tier. CI marks whole modules in `NIGHTLY_ONLY_MODULES` in `scripts/ci_test_tiers.py`; don't move a shared module out of the fast tier if it contains tests that need to stay there. Directly affected tests still run on the relevant PR.
- **Don't restate constants, defaults or re-exports.**

### Sampled mutation check

`scripts/mutation_sample.py` checks that tests still catch small bugs after a
change to the tests, such as a speed-up that shares or fakes work. It needs no
mutation tool. For each module in its fixed sample it applies a seeded set of
mutants (flipped comparisons, `and`/`or` swaps, a dropped `not`, inverted
constants and dropped return values), runs only that module's covering tests
against each one and reports how many mutants they kill:

```bash
pixi run -e dev python scripts/mutation_sample.py --json out/mutants.json
pixi run -e dev python scripts/mutation_sample.py --baseline scripts/mutation_baseline.json
pixi run -e dev python scripts/mutation_sample.py \
  --module src/wgsextract_cli/core/file_lock.py --tests tests/test_file_lock_shared.py
```

`--baseline` exits 1 when a module's tests kill fewer mutants than the
committed baseline: fewer kills of the same mutants, or a lower kill rate once
the module or sample changed. A speed-up PR runs it on its base and its head and
reports both. The script writes each mutant over the module and restores the
original afterwards, so run it in a worktree where nothing else is running.

`pixi run test-smells --check` fails on private-internal patches, whole-argv
asserts or fixed wall-clock thresholds on added or changed lines under
`tests/`, compared with the merge base with `origin/main`. Without `--check`
it only reports findings. The commit hook checks only the staged test files;
PR lint checks all test changes in the PR. If the hook cannot find
`origin/main`, run `git fetch origin main` and retry.

### Local parser fuzzing and paired benchmarks

Two standalone helpers live under `scripts/` for local, on-demand checks only (never collected by pytest or run in PR CI):

- `python scripts/fuzz_parsers.py --iterations 1000 --seed 1` runs seeded random, bit-flip, truncation, and splice mutations against the custom cFASTA, microarray, BGZF/header, and My Genomes catalog parsers, reporting unexpected crashes, timeouts, or memory spikes with a hex reproducer.
- `python scripts/bench_pair.py --cmd-a "..." --cmd-b "..." --rounds 2` (or
  `--ref-a`/`--ref-b` or `--worktree-a`/`--worktree-b` with `--cmd`) runs paired
  ABBA timings and prints per-run times, paired ratios, medians, min/max, and
  speedup as a Markdown table. Use one [timing lease](#timing-leases) around
  the comparison. If each timed command needs its own lease, pass
  `--lease --lease-arg=--exclusive-lock --lease-arg=bench --lease-arg=--headroom --lease-arg=2`
  to the script and set `--lease-cores` and `--lease-mem` from measurements.
  Don't combine `--lease` with an outer lease.

## Make a change with an AI agent

Coding agents follow [AGENTS.md](../AGENTS.md).

1. Install an agent, for example GitHub Copilot CLI (`npm install -g @github/copilot`), and start it in the repository: `copilot`.
2. Pick an issue from the [good first issue](https://github.com/WGSExtract/wgsextract-cli/labels/good%20first%20issue) list and tell the agent the outcome, how to check it, and where to stop. For example:

   > Fix issue #N. Add tests that fail without the change, run `just check`, then open a pull request that closes the issue.

3. Review what it did: read the diff (`/diff` in Copilot CLI, or `git diff`), and check that the tests would fail without the change. Run the command yourself on real data when you have it.
4. Have it push and open a draft pull request, handle the review, then mark it ready and watch CI (`gh pr checks --watch`). Paste failures or review comments back to the agent until it's green.

   For hosted failures, see [CI failure observation and retries](ci_failures.md).

Keep each change small and state how you'll verify it. Most problems show up when the result is checked against real data, not in review.

### Measure agent workflow cost

Run the collector on each host for the same half-open interval. Use local-week
boundaries with the UTC offset at each endpoint (which can differ across a
daylight-saving change). Set `--calendar-zone` to the week's time zone for
the daily counts; it does not change the collection bounds. Keep the output
in the ignored `out/` directory:

```sh
mkdir -p out/efficiency
python -m scripts.agent_workflow_usage collect \
  --start 2026-11-16T00:00:00-08:00 --end 2026-11-23T00:00:00-08:00 \
  --calendar-zone America/Los_Angeles \
  > out/efficiency/host-a.json
python -m scripts.agent_workflow_usage summarize \
  out/efficiency/host-a.json out/efficiency/host-b.json \
  > out/efficiency/week-summary.json
```

`summarize` uses `gh` to ask GitHub for **all** repository PRs merged in the
collections' window, including PRs by other people and merges to feature
branches. It sends only the repository and time bounds. To summarize offline,
pass `--merges` with a previously verified count for those exact bounds.
`collect` is always offline and reads retained Copilot CLI SQLite accounting,
not prompts or transcripts. Tokens include cached prompt plus output; root
and subagent are role proxies. The token total sums the available counts.
The token rate is `null` if any call in that role lacks a prompt or output
count; the summary reports both missing counts. `call_coverage_by_collection`
lists daily counts in input file order (`null` for older files without daily
counts). Zero means no retained repository calls were found, not that the
host was idle; a nonzero count does not prove the records for that day are
complete. Check those counts and record any missing hosts or days before
comparing weeks. Pooled rates describe the retained calls, not activity from
hosts or days without records.

#### Operational metrics for the same Pacific week

The usage script measures AIU, tokens, and prompt sizes only. The normal
`pr-coord --project wgsextract-cli report` uses UTC weeks. To get the
coordinator's operational metrics on the same Pacific bounds, call its
collectors directly from a configured installation (using `pr-coord`'s
Python). Run once on the controller with `mode=github` for review-round and
superseded-workflow metrics, and on each measured host with `mode=polling` for
local foreground polling tool-hours. Only the GitHub mode makes API requests.

```sh
mkdir -p out/efficiency
mode=github
start=2026-11-16T00:00:00-08:00
end=2026-11-23T00:00:00-08:00
python - "$mode" "$start" "$end" > "out/efficiency/pacific-$mode.json" <<'PY'
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

mode, start, end = sys.argv[1:]
lo, hi = (int(datetime.fromisoformat(bound).timestamp()) for bound in (start, end))
tool = shutil.which("pr-coord")
if tool is None:
    raise SystemExit("pr-coord is not installed")
sys.path.insert(0, str(Path(tool).resolve().parent))
from efficiency_github import GitHub
from efficiency_local import certification, sessions
from runtime import Project

project = Project("wgsextract-cli", required=True)
if mode == "github":
    markers = set(project.get("certification", "busy_markers", [])) | {
        "No available certification host", " is held by ",
    }
    certs, _, _ = certification(project.data / "logs", lo, hi, markers)
    metrics = GitHub(project).collect(lo, hi, certs)
    keys = ("merged_prs", "review_rounds_p50", "review_rounds_p90", "superseded_hosted_runs")
    notes = []
elif mode == "polling":
    metrics, notes = sessions(project, lo, hi)
    keys = ("polling_hours",)
else:
    raise SystemExit("use github or polling")
print(json.dumps({"metrics": {key: metrics.get(key) for key in keys}, "notes": notes}))
PY
```

Use the same `start` and exclusive `end` as the usage collections. The polling
collector reads retained local tool execution events and clips completed spans
to the interval. Keep the checkout and any repository aliases configured on
each host. Save each host's result separately and sum the observed tool-hours
(they can overlap); report missing traces as missing. For the per-100-merge
rates, multiply the polling hours and the superseded hosted-run count by 100
and divide each by the all-repository merge count from `summarize` (leave the
rates unavailable if no PRs merged). Review percentiles include merged PRs
with no Copilot review.

## Live dev server & browser annotations

`scripts/dev_annotate_proxy.py` runs a local HTTP reverse proxy in front of the
Web UI development server. It injects `scripts/dev_annotate_ui.js` into
`200 OK` HTML pages so you can click any element in the browser (`Annotate` in
the dev build bar, or `Alt+A`), write a note, and either deliver the structured
prompt to a local coding agent or save it in `out/dev-annotations/queue.jsonl`.

The proxy uses only the Python 3.13 standard library, binds loopback
(`127.0.0.1:8781`) by default, validates incoming `Host`/`Origin` headers, and
rejects non-loopback `--listen` addresses unless `--allow-non-loopback` is
passed explicitly on the CLI.

### Start the dev server and proxy

1. Start the Web UI development server with `WGSE_DEV_BUILD=1` so the dev build
   bar is rendered. `just gui-run` serves the Web UI on `http://127.0.0.1:8787`
   by default (or set `PORT=8780` to use `8780`):

   ```bash
   WGSE_DEV_BUILD=1 just gui-run
   ```

   The Web UI server is the HTML upstream for the annotation proxy. If you also
   run the CLI HTTP/JSON API server directly, it uses `--listen` (for example
   `pixi run wgsextract serve --listen 127.0.0.1:8780` or
   `wgsextractd --listen 127.0.0.1:8780`).

2. Start the annotation proxy in a second terminal, pointing `--upstream` at
   the Web UI server (`http://127.0.0.1:8787`, or `http://127.0.0.1:8780` if
   you started it with `PORT=8780`):

   ```bash
   pixi run python scripts/dev_annotate_proxy.py serve \
     --upstream http://127.0.0.1:8787 \
     --listen 127.0.0.1:8781
   ```

3. Open `http://127.0.0.1:8781`, click **Annotate** (or press `Alt+A`), pick an
   element, and choose **Send & execute** (`Cmd/Ctrl+Enter`) or **Save TODO**.
   Click **Queue** to inspect, resend, mark done, or delete saved annotations.

Persistent local overrides can live in an untracked TOML file passed via
`--config` (for example `--config out/dev-annotations/proxy.toml`;
`allow_non_loopback` is intentionally CLI-only):

```toml
[dev_annotate]
listen = "127.0.0.1:8781"
upstream = "http://127.0.0.1:8787"
sink = "auto"
```

### Private remote access over Tailscale Serve

To inspect and annotate the local dev server from another device on your
private tailnet without binding the proxy to a public interface, keep the proxy
on `127.0.0.1:8781`, pass the HTTPS Serve origin via `--allowed-origin` (or
`allowed_origins` in TOML), and expose it through Tailscale Serve:

```bash
pixi run python scripts/dev_annotate_proxy.py serve \
  --upstream http://127.0.0.1:8787 \
  --listen 127.0.0.1:8781 \
  --allowed-origin "https://<tailnet-host>:8443"

tailscale serve --https=8443 http://127.0.0.1:8781
```

Stop the listener when finished with `tailscale serve --https=8443 off`.

### Agent delivery recipes

The default `--sink auto` checks `pi-intercom`, then `claude-tmux`, and falls
back to `queue` if no live session matches `--repo`.

**Pi (`pi-intercom`)**

Discovers `pi-intercom` on `PATH` or under
`~/.pi/agent/npm/node_modules/pi-intercom/cli.mjs` (override with
`--pi-intercom-cli`) and sends to the live non-worker Pi session matching
`--repo`:

```bash
pixi run python scripts/dev_annotate_proxy.py serve \
  --upstream http://127.0.0.1:8787 \
  --sink pi-intercom
```

**Claude Code (`claude-tmux`, `claude-print`, or `queue` CLI)**

Deliver into an interactive Claude Code `tmux` pane whose working directory
matches `--repo` (or specify `--tmux-target session:0.0`; the proxy verifies
the pane's foreground command is `claude` immediately before pasting):

```bash
pixi run python scripts/dev_annotate_proxy.py serve \
  --upstream http://127.0.0.1:8787 \
  --sink claude-tmux
```

Launch supervised `claude -p <prompt>` children asynchronously in the
background when no interactive pane is attached (bounded by
`--claude-max-concurrent` and `--claude-timeout`):

```bash
pixi run python scripts/dev_annotate_proxy.py serve \
  --upstream http://127.0.0.1:8787 \
  --sink claude-print \
  --claude-timeout 300 \
  --claude-max-concurrent 2 \
  --claude-flags "--permission-mode acceptEdits"
```

Or keep the proxy in queue mode (`--sink queue`) and let Claude Code, a shell
loop, or a hook drain `queue.jsonl` with the `queue` subcommands:

```bash
pixi run python scripts/dev_annotate_proxy.py queue list --status queued
pixi run python scripts/dev_annotate_proxy.py queue next --prompt
pixi run python scripts/dev_annotate_proxy.py queue done ann-1234abcd
```

**Codex or custom agents (`command`)**

`--sink command` splits `--sink-command` with `shlex.split` (without a shell)
and writes a JSON object (`{"item": ..., "prompt": ..., "repo": ..., "queue": ...}`)
to the command's standard input with a 30-second handoff timeout. For long-running
coding agents such as Codex, spawn the job asynchronously and exit 0 to
acknowledge handoff:

```bash
pixi run python scripts/dev_annotate_proxy.py serve \
  --upstream http://127.0.0.1:8787 \
  --sink command \
  --sink-command "python3 -c 'import json, subprocess, sys; d = json.load(sys.stdin); subprocess.Popen([\"codex\", \"exec\", d[\"prompt\"]], cwd=d[\"repo\"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)'"
```

### Agent resource limits

On Linux, skill-dump's agent launchers use `agents.slice` with automatic RAM
ceilings: 80% of RAM for all agents and 20% per tool command. Check
`/proc/self/cgroup` for `agents.slice`. Inside it, lease only heavy, timed,
GPU, VM or disk-reserving work. Outside it, also run ordinary tests, lint,
builds, browser runs and dev servers through:

```sh
agent-coord run --cores N --mem SIZE --label "what" -- COMMAND
```

Linux and Windows enforce the cap; macOS only reserves the resources. On
macOS, keep chains short, run one at a time and stop runs whose memory or
logs keep growing. The enforced cap stops a runaway inside its command
instead of letting it take down the host ([recursing browser test (#2011)](https://github.com/WGSExtract/wgsextract-cli/issues/2011)).

Use a stable label and an explicit size for routine jobs. A new label can
otherwise inherit the size of this project's larger jobs.

| Task | `--label` | `--cores` | `--mem` | Observed peak RAM |
| --- | --- | ---: | ---: | --- |
| `just lint` (without typing) | `wgse lint` | 2 | `1G` | 0.1 GB for batch lint |
| `just typecheck` or `pixi run --no-install -e dev typecheck-platforms` | `wgse typecheck` | 3 | `3G` | 2–2.3 GB with a cold cache |
| Focused pytest selection | `wgse focused pytest` | 2 | `2G` | Usually 0.2–1.5 GB |
| Full pytest suite, four workers | `wgse full pytest` | 4 | `6G` | 3.3–5.5 GB on macOS |
| GUI lint, tests or browser checks (not native builds) | `wgse gui checks` | 2 | `3G` | 1.4–2.3 GB |
| Local PR certification, generic layer | `wgse certify generic` | 4 | `8G` | 7.5 GB at the 95th percentile across sampled certification leases on macOS |

Keep at least `3G` for a type check even if the last run had a warm cache.
These are starting sizes; give larger selections or builds room based on their
own peaks. Native certification has platform-specific requirements. Run
[`just certify --preflight` with the intended layer flags](ci_routing.md#certifying-a-pr)
before requesting a local certification lease.

#### Timing leases

Use `--exclusive-lock bench` to keep local timing runs apart and `--headroom N`
to keep N extra cores unclaimed. Other jobs can still use the remaining
capacity. For example, for a comparison measured to use two cores and fit in
2 GiB:

```sh
agent-coord run --cores 2 --mem 2G --exclusive-lock bench --headroom 2 \
  --label bench-pair -- pixi run --locked -e dev python scripts/bench_pair.py \
    --cmd-a "..." --cmd-b "..." --rounds 2
```

Set the tool's thread limit to match the core claim. Use a representative slice
or `agent-coord history --peaks LABEL` to size cores and memory for the actual
workload. Start with two unclaimed cores as a buffer. When choosing a shared
host, leave room outside both the claim and its headroom for ordinary jobs:
the median ordinary job blocked by whole-machine benchmarks in the December
2026 [compute audit (#3112)](https://github.com/WGSExtract/wgsextract-cli/issues/3112)
requested two cores.

Keep the rounds of one comparison together and schedule longer campaigns for
quiet hours. Compare paired ratios and spread against a quiet run before relying
on a small difference: the lock does not isolate memory bandwidth, disk, or
work outside the coordinator. Adjust headroom or rerun on a quiet host if
concurrent work changes the conclusion. Reserve whole-machine isolation for
results that need it, such as final measurements of whole-system power, and
record why.

### Agent handoffs

Implementers hand off topic commits and evidence to the supervisor, who owns
PR watches. Record state, commits, checks and log paths, blockers and next
action in `out/<issue>/handoff.md`, along with the PR/head or job, result
path and these two fields:

```text
Wait handed to supervisor: `exec agent-wait --timeout 2h run 123 -R WGSExtract/wgsextract-cli`

Resume when it ends: fix the failures in out/123.log, or report the run green
```

Write `Wait handed to supervisor: none` when nothing is pending. Otherwise let
the helper write both fields. It prints them and exits at once, without
waiting:

```sh
python scripts/agent_handoff_wait.py run 123 --issue 45 --then "fix failures or report green"
python scripts/agent_handoff_wait.py pr-checks 67 --issue 45 --then "fix failures"
python scripts/agent_handoff_wait.py file out/45/result.json --issue 45 --then "summarise the result"
```

**Implementer:** do not launch the command or read its output, even in the
background. Copy both lines into the final reply and end the turn; that reply
is the handoff. A command that finishes within about two minutes is not a wait
to hand over: run it normally.

**Supervisor:** run `python scripts/agent_handoff_wait.py check --issue 45` in
the topic's worktree and send the handoff back if it fails. Launch the recorded
command as its own attached background command with a completion notification,
then resume the same agent with the exit status when it ends. `agent-wait` exits
0 on success, 124 on timeout, 125 if its owner exited and 130 if interrupted.
Do not loop over status reads or capped wait tools in model turns.

Implementers spent 14.9 agent-hours blocked on their own waits on December
26–27, 2026, although the rules already said to hand them over
([compute audit (#3112)](https://github.com/WGSExtract/wgsextract-cli/issues/3112)).

#### Waits on another host

Never keep an SSH session open on `sleep`, or poll a host with SSH calls in a
loop. Start the job detached on that host, then hand over a watch that runs
there and reports once:

```sh
ssh HOST 'cd REPO && agent-coord run --detach --unit job-45 --notify-on-fail SUPERVISOR \
  --label "kind of job" -- sh -c "COMMAND && touch /ABSOLUTE/out/45/PASS"'
python scripts/agent_handoff_wait.py systemd job-45.service --host HOST \
  --issue 45 --then "if out/45/PASS exists record the numbers, else read the job log"
```

- On Linux, `systemd` ends when the unit does, but exits 0 for failed
  `agent-coord` jobs too, because their units unload. The result file decides
  whether the job passed. If the unit is already gone, the watch fails with
  `systemd unit not found`.
- On macOS, `launchd gui/UID/job-45` returns a failure if the job failed.
- `file` with an absolute path works on both, but reports only success, so give
  it a `--timeout` near the expected run time.
- To wait in a lease queue on that host, use `lease ID`.
- The watch needs `agent-wait` on the host (installed with skill-dump) and ends
  when the connection drops. It does not support Windows hosts.

`tests/test_remote_wait_guard.py` rejects tracked scripts that sleep over SSH.

Detach only jobs that must outlive the session; give each a living owner, a
result file and a failure alert.

### Read many PRs at once

One `gh pr view` per PR took 6.7 seconds for 12 PRs; one list call with the
same fields took 0.57 seconds
([compute audit (#3112)](https://github.com/WGSExtract/wgsextract-cli/issues/3112)):

```sh
gh pr list --state open --limit 100 \
  --json number,title,headRefOid,isDraft,mergeStateStatus,reviewDecision,statusCheckRollup
```

`gh issue list --json` does the same for issues; the [authorship rules for
reading issue text](../AGENTS.md#supervisor-model-and-issue-queue) still apply.
In Python, `read_many` in `scripts/ci_github.py` reads chosen PR or issue
numbers in batches of 25. Before enqueueing, still run `pr_checks_ready.py` on
live checks: a list result can be out of date.

## Retire stale agent worktrees

Retire a worktree after its topic merges into the batch, its batch PR merges,
or work stops (the stop point is reached, research is done, or work is
abandoned). Leave worktrees with uncommitted changes or unpushed unique
commits in place. Before running `git worktree remove`, archive the worktree's
untracked `out/` contents under `out/archive/<worktree>/` in the primary
checkout. Keep the branch even if work never merged. Do this before
`gh pr merge --delete-branch`, which can remove the worktree and its untracked
`out/` without saving the evidence.

The `cleanup-worktrees` command for Linux and macOS lives in
[skill-dump's workstation tooling](https://github.com/theontho/skill-dump/tree/main/tools/worktree-cleanup).
Run `skill-dump update` and follow that guide to configure the primary
checkout, GitHub repository (`WGSExtract/wgsextract-cli`) and maintainer
account locally. Keep `scratch` as the worktree directory to audit the same
scope as before. Set `sibling_worktrees = true` in the local config to also
check registered `../wt-*` and `../wt-batch/*` worktrees. If `origin` still uses
the former GitHub URL, add `origin_aliases = ["theontho/wgsextract-cli"]` to
the local config or update `origin` to the canonical URL.

Run `cleanup-worktrees` from the primary checkout on `main` for an offline
dry run using local `origin/main`. Add `--github` to check PR eligibility
using `gh`. Review the private report in `out/worktree-cleanup/` before using
`--apply`. The tool archives recognized evidence under
`out/archive/<worktree>/<run>/` before removal; leave worktrees in place if
any untracked `out/` contents cannot be archived.

On macOS, a normal dry run checks only the current user's processes. Applying
requires `--inspector` to check all users with read-only `lsof` via
non-interactive `sudo`. First verify `--inspector` in a dry run; keep the
cleanup command itself unprivileged. There is no macOS cleanup schedule.

On Linux, `--apply` requires `--github`. The optional socket inspector does
not support `sibling_worktrees = true`; keep sibling worktrees out of the
inspector-backed schedule. Without the inspector, cleanup stops if it cannot
verify process activity. Disable any former Linux schedule before migrating and
verify the installed inspector with a dry run before approving a replacement.

Worktrees can still use `just certify-setup --link-reference` with
[shared certification references](ci_routing.md#writer-self-certification).
The agent tool checks incoming links from the store and other worktrees
before removing a checkout.

## Release a change

Merged changes ship in the next release; see [releasing.md](releasing.md).
