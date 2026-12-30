# CLI installation and removal

For the platform walkthrough, see the [site install guide](https://wgsextract.github.io/wgsextract-cli/install.html).
For source development, use [developer setup](developer_setup.md) instead.

The standalone Python package requires Python 3.13 or later, matching the
installer, the default Pixi environment, and the full CLI test suite.

## Install

macOS and Linux x86_64 or native ARM64 (`linux-aarch64`):

```bash
curl -fsSL https://raw.githubusercontent.com/WGSExtract/wgsextract-cli/main/install.sh | sh
```

The bootstrap script comes from `main`, but installs the latest published
GitHub release, not `main`. It creates `wgsextract-cli/` in the current
directory (or beside a downloaded `install.sh`) with the app in `app/`,
Pixi files in `.pixi/`, and the `wgsextract` launcher and `uninstall.sh`.
On macOS it checks for Xcode Command Line Tools first.
When upgrading, the installer restores the previous app if Pixi setup or
verification fails. A successful upgrade rebuilds the default environment.
If the Pixi environment location stays the same, optional environments are kept.
The installer refuses to move existing local optional environments to a
detached location because their installed files can contain absolute paths.

Linux ARM64 phase 1 supports default alignment/CRAM/calling/export, VEP,
native Yleaf-derived Y-DNA analysis and Haplogrep 3. GATK fails before
execution because its native kernels are not yet qualified. DeepVariant's
[experimental native CPU build](deepvariant-arm64.md#native-build-without-docker)
can be installed from the checksum-verified `linux-deepvariant-6` package or
built from source. Its [Docker alternative](deepvariant-arm64.md#docker-image)
still requires building the image yourself; there is no published ARM64 image
or silent Java or x86-emulation fallback. See [Linux ARM64](linux-arm64.md).
Releases v0.6.5 and earlier lack ARM64 support. To test unreleased support
instead of a release, select `main` explicitly:

```bash
curl -fsSL https://raw.githubusercontent.com/WGSExtract/wgsextract-cli/main/install.sh | WGSEXTRACT_REF=main sh
```

On Windows, download the current `install_windows.bat` from
[`main`](https://raw.githubusercontent.com/WGSExtract/wgsextract-cli/main/install_windows.bat)
alone into an empty local NTFS/ReFS folder (it downloads and verifies the latest
published release ZIP automatically), or clone/unzip the release, then run
`.\install_windows.bat` from PowerShell. It installs Pixi if missing and installs
the CLI and WGS Extract's native builds of samtools, bcftools, BWA, bwa-mem2,
minimap2, fastp and samblaster into Pixi. If the installer writes
a user-scope `wgsextract.cmd` launcher in the install folder, run
`.\wgsextract.cmd`. Otherwise, run `pixi run wgsextract` from the install
folder; this command also works when the launcher is present.
Historical note: the v0.17.2 installer did not write that launcher.
The current standalone installer checks the downloaded source archive in a
private staging directory before publishing it into the install directory,
without overwriting existing files. Rerun it in the same folder if source publication is interrupted. No WSL
or MSYS2 is needed. See [Windows](windows.md).

## Installer options

The standalone installers verify the source archive before extracting it when
installing the latest release or a versioned release tag. The new release
archives and their `.sha256` files come from the same GitHub release. The
installers carry digests for existing releases through v0.9.0, whose archives
come from GitHub's source archive service. A missing or mismatched digest
stops installation.

An explicit development ref (such as `WGSEXTRACT_REF=main`) or a custom
`WGSEXTRACT_ARCHIVE_URL` does not use a release digest. For those inputs,
pass a trusted 64-digit digest with `sh install.sh --archive-sha256 HASH`
(or `sh -s -- --archive-sha256 HASH` when piping to `sh`). The standalone
Windows installer accepts the same option for ZIPs.

These are installer inputs, not runtime CLI configuration. Set them before
running `install.sh`:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `WGSEXTRACT_INSTALL_DIR` | `wgsextract-cli` next to `install.sh`, or `./wgsextract-cli` for `curl \| sh` | Install location |
| `WGSEXTRACT_RELEASE_TAG` | latest GitHub release | Release tag, or `latest` |
| `WGSEXTRACT_REF` | `WGSEXTRACT_RELEASE_TAG` | Git ref, or `latest` |
| `WGSEXTRACT_ARCHIVE_URL` | Verified release archive for `WGSEXTRACT_REF` | Exact source archive URL or local path |
| `WGSEXTRACT_BIN_DIR` | `$WGSEXTRACT_INSTALL_DIR` | CLI launcher directory |
| `WGSEXTRACT_PIXI_HOME` | `$WGSEXTRACT_INSTALL_DIR/.pixi` when Pixi is missing | Install SHA-256-verified pinned Pixi here; an existing Pixi on `PATH` or in `~/.pixi` is reused |
| `WGSEXTRACT_PIXI_CACHE_DIR` | `$WGSEXTRACT_INSTALL_DIR/.pixi/cache` | Pixi package cache |
| `WGSEXTRACT_PIXI_ENV_DIR` | `$WGSEXTRACT_INSTALL_DIR/app/.pixi/envs` | Pixi environment location |
| `WGSEXTRACT_NO_OPEN` | unset | `1` skips opening Finder on macOS |

Leave `WGSEXTRACT_BIN_DIR`, `WGSEXTRACT_PIXI_HOME`,
`WGSEXTRACT_PIXI_CACHE_DIR` and `WGSEXTRACT_PIXI_ENV_DIR` unset to keep the
installation together. Pin `WGSEXTRACT_RELEASE_TAG=vX.Y.Z` for reproducible
installs; use `WGSEXTRACT_REF=main` or `WGSEXTRACT_ARCHIVE_URL=<url>` for testing.

When Pixi is missing, installers verify the pinned release's SHA-256 before
running it; they do not execute unsigned upstream installer scripts.
Updating the Pixi pin also requires updating its trusted release digests.
Reference installation has separate [sequence-dictionary checks](reference-genomes.md#verification-and-gene-maps).

## Running

| Install type | Command |
| :--- | :--- |
| `install.sh` | `./wgsextract-cli/wgsextract`, or add `wgsextract-cli/` to `PATH` |
| `install_windows.bat` with a user-scope launcher | `.\wgsextract.cmd`, or add the install folder to `PATH` |
| Published v0.18.2 `install_windows.bat` (user scope) | `pixi run wgsextract`, from the install folder |
| `install_windows.bat --scope machine` | `wgsextract` (added to machine `PATH`) |
| Source checkout | `pixi run wgsextract`, from the repository directory |

Guides write plain `wgsextract`; substitute your launcher.
[Optional environments](developer_setup.md#pixi-environments) require explicit
setup; the CLI never installs tools during a feature run.

### macOS: OpenMP `Error #15` with “unknown library”

An interrupted process can leave an unwritten LLVM OpenMP registration in
`/private/tmp`. If macOS reuses that PID, OpenMP may report a duplicate runtime
even when the new process loaded only one. The locked WGS Extract and PharmCAT
environments use Accelerate for bcftools on macOS to avoid this startup path.
Other environments can still load OpenMP, including STRkit, phasing, SMN,
Somalier, FreeBayes, LongTR, bwa-mem3, Clair3, Cyrius and VEP. This can also
affect GATK when it loads Homebrew's `libomp`.

If the error persists, quit affected tools and inspect the entries with
`ls -l /private/tmp/__KMP_REGISTERED_LIB_*`. For an individual entry, confirm
it belongs to your account, is a regular file (not a symlink), and is empty or
entirely zero-filled (`hexdump -C` shows its contents). Use `ps -p PID` with
the numeric suffix and leave the file alone if that PID is active or if you
are unsure. If the PID is absent, recheck immediately before deleting only
that exact file with `rm /private/tmp/__KMP_REGISTERED_LIB_PID` (replace `PID`
with the actual suffix). Never use `sudo` or a wildcard for removal. The CLI
does not sweep the system temporary directory during normal use.

## Uninstall

```bash
./wgsextract-cli/uninstall.sh --yes
```

This removes the installation, launcher, Pixi environments and cache under it.
If `app/reference/`, `app/genomes/` or `app/jartools/` contain files, move them
outside the install directory before uninstalling. The uninstaller refuses to
remove those files or an unexpected top-level entry. Updating by rerunning the
installer keeps the data in those directories.

Configuration is kept unless `--remove-config` is given. If the installer
created `~/.pixi` and it is not shared, interactive runs ask whether to remove
it; `--yes` keeps it unless you add `--remove-pixi`. That also removes Pixi's
entries from simple shell `PATH` assignments without changing the profile's
permissions or other entries. It deletes a profile only if installation
created it and nothing else was added.
The uninstaller also cleans up empty Pixi directories that installation
created, without removing environments or a pre-existing Pixi home.

Custom `WGSEXTRACT_BIN_DIR`, `WGSEXTRACT_PIXI_CACHE_DIR` and
`WGSEXTRACT_PIXI_ENV_DIR` locations are recorded at install time.
`--bin-dir`, `--pixi-cache-dir` and `--pixi-env-dir` override those records.
Other Pixi projects may share those directories, so outside the installation
the uninstaller deletes only this installation's environment folder from the
environment directory (and the directory itself if the installer created it
and it is now empty), and deletes the cache directory only if the installer
created it and it holds no Pixi environments. Protected system directories are
refused as uninstall targets even if they do not exist on the current system.
Before asking to continue, it lists exactly what it will delete, including
config files and Pixi when `--remove-config` and `--remove-pixi` are given.
Use `--keep-pixi-cache` and `--keep-pixi-envs` to keep this installation's
external cache and environments; these flags do not preserve files inside the
installation being removed.

Installs on one computer share large cached data in `~/.cache/wgsextract`
(under `XDG_CACHE_HOME` when set): Dorado models and normalized annotation
resources. Each install records what it created or reused there. Uninstalling,
on Windows too, deletes the entries that no other install has recorded and
keeps the rest, including anything reached through a link. Older
versions kept no record, so what they left stays; delete the folder yourself if
no install is left.
Windows has its [own uninstaller](windows.md).

On every platform, `--remove-config` includes the owned default users
workspace's `~/wgs-extract/config.toml`
(`%USERPROFILE%\wgs-extract\config.toml` on Windows) and legacy per-user
config locations. An otherwise empty default users workspace loses its
ownership marker and directory too. Libraries, other files and their
workspace marker are preserved; unmarked user folders are left alone.
Without `--remove-config`, workspace configuration is unchanged.
