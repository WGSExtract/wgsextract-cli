# Releasing

`pixi run package-smoke` builds a source distribution and a wheel from it,
checks that both contain the compact CLI help index, and runs discovery from
the installed wheel. Builds generate the index without changing the checkout.

One `vX.Y.Z` release ships both the CLI and the WGS Extract desktop app
(`gui/`), which bundles that same CLI release. Most of it is automated; this is
the whole sequence, with what to check at each step.

Release versions match the GitHub milestone they complete (milestone `vX.Y.0` becomes release `vX.Y.0`), starting with `v0.12.0`, which skips `v0.10.x` and `v0.11.x`.

## Data releases (including manual publication)

Before publishing or editing a reference-bootstrap, mirror, index, or other
non-CLI release:

1. Set `--latest=false` with `gh release create` or `gh release edit`, or mark
   the release as a prerelease. In the GitHub web form, clear **Set as the latest
   release** before publishing. Never promote a data tag to Latest.
2. For a manually published reference-bootstrap release, explicitly run
   `gh release edit reference-bootstrap-vX.Y.Z --latest=false` after publication.
3. Check that the repository's `/releases/latest` link still points to a
   published CLI `vX.Y.Z` tag, not the data tag.

The mirror workflows already pass both `--prerelease` and `--latest=false`.
Keep those options when adding or changing automated data-release publication.

## 1. The release

Merging the release PR starts the release. The workflow creates the tag and
publishes only after preflight passes.

1. **Bump the version** on a branch named `release-X.Y.Z`:

   ```bash
   python scripts/bump_version.py X.Y.Z
   ```

   It sets the version in `pyproject.toml`, `pixi.toml` and
   `src/wgsextract_cli/__init__.py`, and points the app's bundle at the same
   release with `gui/scripts/bump-wgsextract-cli.py vX.Y.Z` (the tag file
   `gui/examples/WGSExtract/scripts/wgsextract-release-tag.txt`, the bundle
   version that names the installers).
   The release workflow checks all four versions against the tag. It does not
   update the [website](https://wgsextract.github.io/wgsextract-cli/)
   (`site_src/get.html`, `install.md` and `wgsextract.md`) or the install
   guide (`docs/installation.md`):
   those pages keep pointing at the previous published release and its working
   download links until `release.yml` finishes preflight and publishes every
   asset. Once published, `release-watch` triggers `pages.yml` and *App
   release watch*, and `scripts/update_site_release.py --from-github --verify-urls --pin-to-verified`
   updates the public site and the install guide using staged per-file
   replacement with best-effort rollback
   (and `wgsextract.github.io`'s v6 row via
   `scripts/update_main_site.py`) only after confirming the new release and
   all its installer and archive files are available.

   The `published` tag in `site_src/get.html` is the published-version
   source of truth, not the candidate version in `pyproject.toml`.
   `python scripts/validate_site_sources.py` checks current/published version
   claims, release links and installer filenames on the site and the install
   guide against that tag, without network access. Promotion updates only
   managed current-release claims, links and filenames. Explicit historical
   lines starting with `Since v`, `Historical note:`, or `Releases v… and earlier`
   stay unchanged, including their links. Run this check after updating the
   published pin; do not bump individual pages by hand.

2. **Write the release notes** in `docs/release-notes/vX.Y.Z.md`, in the same
   PR: what users get, under `## Changed`, `## New` and `## Fixes`, plus
   `## Deprecated` when commands are deprecated, and `## Desktop app` for
   app changes, ending with a compare link (`.../compare/vPREVIOUS...vX.Y.Z`).
   PRs record CLI changes under `docs/release-notes/unreleased/` (deprecations
   must be announced there) and app changes under
   [`gui/docs/changelog/unreleased/`](../gui/docs/changelog/unreleased/README.md).
   Assemble both sets of fragments with

   ```bash
   python scripts/release_notes.py assemble X.Y.Z
   ```

   which writes the notes file from the fragments, grouped by section, with
   the title and a compare link from the newest older release tag. It also
   adds a dated release to `gui/docs/CHANGELOG.md`, records the new CLI
   installer target there, and deletes the fragments. Then add a short
   summary under the title. If a fragment lands on main before the release
   PR merges, the PR's checks fail: move its entries into the notes file
   (and the dated changelog entry for a GUI fragment) and delete it. A
   version bump that leaves fragments or has no dated desktop changelog
   entry fails the same way. Run assembly even for a release with no fragments.
   Assembly rebases each fragment's relative links for the notes file and
   desktop changelog destinations, leaving code examples unchanged.
   Keep repository links relative in the notes files. GitHub release bodies
   resolve them from the tag's repository root, not `docs/release-notes/`.
   The workflow runs `github-body` before creating or reusing the draft to
   publish absolute links pinned to that tag, leaving the source unchanged.
   Publication fails if a repository-relative link target does not exist in
   the checked-out release tree; fix the source link before retrying.
   For manual publication, use the same conversion:

   ```bash
   mkdir -p out
   python scripts/release_notes.py github-body vX.Y.Z --output out/release-body.md
   gh release edit vX.Y.Z --notes-file out/release-body.md
   ```

   The deprecated commands are also listed in
   `DEPRECATIONS` in
   `src/wgsextract_cli/commands/registry.py`. A command deprecated in one minor
   release is removed in the next, so a release that reaches a deprecation's
   `remove_in` version removes the command. The PRs since the last release are
   `git log --oneline vPREVIOUS..origin/main`.

3. **Open a PR** titled `Release X.Y.Z` and merge it once CI is green.

   On the merge, `release.yml` checks version parity, lint, type checks and the
   package smoke test on the merge commit, then creates the protected `vX.Y.Z`
   tag to pin the exact candidate while main keeps moving (`preflight` runs the
   full Linux suite via `ubuntu_ci.yml` in parallel with the other OS gates).

   To use the MacBook certification host for a manual Release dispatch, certify
   the existing tag before dispatching `release.yml` from `main`. In a clean
   controller checkout, register the Apple Silicon host as described in
   [Remote certification on owned hosts](ci_routing.md#remote-certification-on-owned-hosts),
   then run:

   ```sh
   git fetch origin tag vX.Y.Z
   git switch --detach vX.Y.Z
   just certify --release-tag vX.Y.Z --remote macos-arm64
   ```

   The controller needs GitHub write permission; the Mac needs no GitHub
   credentials. The remote build and test commands run under `agent-coord`.
   If running directly on a prepared Mac with GitHub access, omit `--remote`
   and reserve the build resources yourself: allow three cores in addition to
   `--workers` for HTSlib's nested build (seven cores with the default four workers).

   Prepare full Xcode, CMake, `samtools`, Pixi and Python 3.11 or newer
   (`python3`) on the Mac's SSH PATH. Check `xcode-select --print-path`;
   select full Xcode with `xcode-select`
   or set `DEVELOPER_DIR` for the worker if it points at Command Line Tools.
   The build scripts set `SDKROOT` to the selected Xcode's macOS SDK. The
   aligners and DeepVariant keep the hosted deployment targets (macOS 13 and
   14 respectively), including when using a newer SDK. DeepVariant downloads
   the WGS weights from the last published macOS DeepVariant release and
   checks `native/deepvariant/weights-sha256.txt` before building. It never
   reconverts weights. The certifier checks that `convert_weights.py` and the
   pinned `DEEPVARIANT_IMAGE` match the successful hosted run named in the
   weights release notes. Missing provenance or inputs, conversion input
   changes, or a missing or mismatched asset leave the gate to hosted CI.

   Prepare the locked environments and reference inputs as in
   [Certifying a PR](ci_routing.md#certifying-a-pr) in the tag's worker checkout
   (`~/src/wgsextract-cli/scratch/certify-<sha>` for SSH). The tag command
   runs the full macOS CLI suite, package smoke, and real-data benchmark and
   tests. The benchmark may download the public release-backed dataset.
   The full suite also needs the prepared `imputation` environment.
   Wait for `local-ci/macos-arm64` to succeed to avoid running the hosted CLI
   gates. A PR certification does not count. The native build certifications
   are independent: a missing CLI environment does not invalidate a passed
   build gate. The automatic Release run after merge doesn't wait for
   certification. Leave that run alone; if a retry is needed, certify the
   tag before dispatching the retry. Tags predating release certification
   use hosted macOS.

   Before a manual Release dispatch or preflight rerun, use the
   [macOS dispatch precheck](ci_routing.md#macos-runner-budget) to avoid
   competing with already-routed hosted jobs.

   Release dispatches the following workflows against that tag and checks
   the returned run IDs and commit SHA. All dispatched gates must finish
   successfully. A current, successful certification from an authorized
   repository writer for the full macOS CLI suite covers `macos_ci.yml` and
   the macOS leg of `cli_smoke.yml`. Linux and Windows smoke, the builds that
   produce the published release artifacts, and Install Lab remain hosted.
   Missing, invalid or unsuccessful certification leaves the corresponding
   gates hosted. To avoid competing for hosted macOS runners, Release
   starts with CLI smoke
   and dispatches the other macOS-using workflows one at a time as each
   succeeds. Workflows without macOS jobs run in parallel. On retry it
   waits for any still-running macOS gates on that tag. Before publishing,
   Release verifies that the smoke attempt has not changed and rechecks the
   local statuses it relied on. If GitHub confirms that the only unsuccessful
   job in a macOS gate was cancelled before a hosted runner was assigned, Release
   retries that job up to three times in the same run. The preflight controller has a
   six-hour limit.

   A preflight reuses any gate that already passed as a dispatch of the exact
   tag and commit, so a retry dispatches only the failed or missing gates.
   GitHub's API doesn't show dispatch inputs, so the gates whose inputs change
   what a run proves put them in the run name, and only a run with the name
   Release's own dispatch gets counts: the full CLI smoke (or the Linux and
   Windows smoke with local certification), `GUI distribution: vX.Y.Z
   (candidate)`, `Install Lab: app run RUN (candidate)` naming the reused GUI
   run and created after it finished, and `CI Ubuntu: full suite` and
   `CI Windows: full suite`. Tags from before these run names give every
   dispatch of those workflows its default name, so their runs aren't reused.
   A reused run must still be on the attempt that was selected. A reused GUI
   run's release artifact must still be unique and unexpired; publishing
   uploads that run's artifact. A new GUI run always gets a new Install Lab run.

   The macOS build gates (`macos_aligners.yml`, `macos_deepvariant.yml`,
   `macos_clair3.yml`) build and test only; the release ships none of their
   output. `just certify --release-tag` skips a gate if it has a valid local
   status on the tagged commit or a successful first-party run with the same
   build inputs, and prints which evidence it reused. Otherwise the Mac runs
   the hosted build and test commands and reports `local-ci/macos_aligners`,
   `local-ci/macos_deepvariant` or `local-ci/macos_clair3` on the exact commit.
   Each status records the input hash and the Mach-O minimum OS (`minos`). The
   aligner values are in BWA, BWA-MEM2, bwa-mem3 and minimap2 order. Clair3
   reports `n/a` only after unpacking the built Conda package and checking
   that it ships no Mach-O files.

   Release preflight accepts either a valid matching local status or a
   successful first-party run with the same build inputs on any commit. It
   dispatches the hosted gate if neither is available. The hash covers the
   sources and recipes (`native/` apart from `native/deepvariant/` and
   `native/clair3/` for the aligners, `native/deepvariant/` and
   `native/tests/` for DeepVariant, `packaging/wgse-clair3/` and `native/clair3/`
   for Clair3), `LICENSE`, the workflow, shared build scripts and local actions.
   Markdown, the runner image, Homebrew packages and the Clair3 channel solve
   aren't part of the match. A successful run can be of any age: a match
   shows that the inputs built then, not that they build today. The preflight
   log names the evidence that satisfied each build gate.

   The gates:

   - `ubuntu_ci.yml`, `windows_ci.yml`, `macos_ci.yml`, and `linux_arm64.yml`
     (full test suites; these workflows also run nightly on `main`).
   - `linux_aligners.yml`, `macos_aligners.yml`, `linux_deepvariant.yml`,
     `macos_deepvariant.yml`, and `macos_clair3.yml` (build/test only; no
     native tool releases).
   - `gui-tauri-installer.yml` (Windows x64 install/uninstall lifecycle; its
     ARM64 run is [on demand](../gui/devdocs/distribution.md#windows-installer-lifecycle-test)) and
     `gui-distribution.yml` (signed installers and `latest.json` as artifacts).
   - `pharmcat_e2e.yml`, `gkl_windows.yml`, `gatk_windows.yml`, and
     `cli_smoke.yml` (package and real-data benchmark smoke).
   - `install_lab.yml`, after GUI distribution succeeds. It receives the
     distribution run ID and exercises those installers against the
     candidate CLI from the tree, with Windows negative controls. The
     publicly pinned CLI install is tested after publication (section 3).

   These workflows also accept manual dispatches for targeted diagnosis.
   The release-only checks do not run on PRs, in the merge queue, or on a
   nightly timer. The [nightly OS suites](ci_routing.md#setup-checks-on-prs-and-the-daily-backstop)
   continue to report regressions on main.

   Once preflight passes, Release creates the draft, uploads the validated
   distribution's exact artifact, and publishes the installers and updater feed
   together. It also uploads `wgsextract-cli-source.tar.gz` and
   `wgsextract-cli-source.zip` built from the tagged commit, with one `.sha256`
   file per archive. The standalone installers use those digests before
   extraction. To verify an asset independently, hash it with `sha256sum`
   (or `Get-FileHash -Algorithm SHA256` on Windows) and compare with its
   `.sha256` file. Installed apps use the release's `latest.json`. The native Windows
   tools aren't part of it: `pixi.toml` pins their own packages (see
   [packaging/windows/README.md](../packaging/windows/README.md)).

   Check the *Release* run on the merge commit and its linked preflight runs.
   If a check fails or times out, the candidate stays unpublished. For a transient
   failure, rerun the failed jobs on **Release**
   (`gh run rerun RUN --failed`) to start a new preflight, which redoes only the
   gates that haven't passed, or dispatch `release.yml` from `main` to retry
   the current version's existing tag. A rerun uses the release controller
   from the commit the run was dispatched from; a fresh dispatch uses the one
   on `main`. Either way every gate must pass on the unchanged tag. If the tagged
   code is wrong, leave that tag unpublished; fix the code and cut a fresh
   version. Do not move a release tag. A release only
   becomes latest if no newer version is already published; if GitHub can't
   confirm that, the run stops without publishing.

   The "Protect release tags" ruleset lets only admins, maintainers and
   deploy keys create `v*` tags, so the workflow pushes the tag with a deploy
   key: `RELEASE_TAG_DEPLOY_KEY`, a secret of the `release-tag` environment,
   which only `main` can use. To replace the key, add a new write deploy key
   and set the secret to its private key
   (`gh secret set RELEASE_TAG_DEPLOY_KEY --env release-tag < key`), then
   delete the old deploy key.

Without a notes file, even a green Release run leaves the draft with generated
notes. **Wait for the entire Release run to pass** before editing and publishing
it on GitHub. Don't mark an older version as latest. Do not push release tags
by hand: old commits still have the workflow that published on tag pushes
before preflight was introduced. Start or retry Release from `main`.

4. **Pin the output-contract baseline** once the tag exists, in a follow-up
   PR: `git fetch origin tag vX.Y.Z`, then
   `python scripts/output_contracts.py pin --release vX.Y.Z` writes
   `contracts/baselines/vX.Y.Z.json` (the tag, its commit and a digest) from
   the tag's own files, and the PR removes any `approved_breaks` entries the
   new baseline absorbed. After `vX.Y.Z` is published and all assets are live,
   you can also run
   `python scripts/update_site_release.py --from-github --verify-urls`
   in the same PR to bring the committed fallback copies in `site_src/`
   and `docs/installation.md` up to date
   (`pages.yml` already resolves the newest published complete release when
   deploying). Later changes are compared
   with the pinned baseline; see [output contracts](output-contracts.md).

### Recover a skipped rolling catalog update

A release can publish its app and per-release catalog successfully while skipping
an update of the rolling `data-catalog` release. The Release job summary lists
entries that would be removed, replaced by older content, or restricted to a
narrower app-version range. Unchanged compatible entries keep their existing
bounds; new entries alone do not require an override.

The `allow_rolling_catalog_removals` manual Release input is an explicit override
for an **unpublished** release. Once the app tag is published, dispatching Release
again stops at "already released; nothing to do". To approve those removals after
publication, rebuild and upload only the rolling catalog as follows. This does
not republish the app, change its per-release assets, or move its tag.

Use a checkout containing the current `scripts/data_catalog.py`. The commands
below copy that helper into a detached worktree of the published tag, so it reads
that tag's bundled data rather than current main's data. Replace `vX.Y.Z` with the
published tag. Coordinate with release maintainers so no Release run or other
catalog upload overlaps this recovery.

```sh
set -e
repo=WGSExtract/wgsextract-cli
tag=vX.Y.Z
git fetch origin "refs/tags/$tag:refs/tags/$tag"
gh release view "$tag" --repo "$repo" --json isDraft --jq '.isDraft' | grep -qx false
git worktree add --detach out/catalog-recovery/source "$tag"
mkdir -p out/catalog-recovery/source/scratch
cp scripts/data_catalog.py out/catalog-recovery/source/scratch/data_catalog.py
cd out/catalog-recovery/source
mkdir -p out/catalog-recovery
gh release download data-catalog --repo "$repo" -p data-catalog.json \
  -O out/catalog-recovery/existing.json
pixi run --locked -e default python scratch/data_catalog.py sync-release \
  --tag "$tag" --existing out/catalog-recovery/existing.json \
  --output out/catalog-recovery/data-catalog.json \
  --github-output out/catalog-recovery/decision.txt \
  --github-summary out/catalog-recovery/summary.md \
  --allow-rolling-removals
pixi run --locked -e default python scratch/data_catalog.py validate \
  out/catalog-recovery/data-catalog.json
cat out/catalog-recovery/decision.txt
if [ -f out/catalog-recovery/summary.md ]; then cat out/catalog-recovery/summary.md; fi
```

Review the generated catalog and every reported blocker before continuing. The
explicit flag permits the reported losses; it does not make them compatible with
older apps. Keep the original catalog as rollback evidence. Immediately before
upload, re-download the rolling catalog and compare it with the original. If it
changed, stop and rebuild against the new catalog instead of overwriting it.

```sh
if grep -qx 'action=create' out/catalog-recovery/decision.txt && \
   grep -qx 'update_rolling=true' out/catalog-recovery/decision.txt; then
  gh release download data-catalog --repo "$repo" -p data-catalog.json \
    -O out/catalog-recovery/latest.json
  cmp out/catalog-recovery/existing.json out/catalog-recovery/latest.json && \
    gh release upload data-catalog --repo "$repo" --clobber \
      out/catalog-recovery/data-catalog.json \
      out/catalog-recovery/data-catalog.json.sha256
else
  echo "No rolling update requested; nothing uploaded."
fi
```

The upload replaces only the rolling JSON and its matching checksum. Keep this
worktree until its evidence has been archived, then follow the normal
[worktree retirement procedure](developer_setup.md#retire-stale-agent-worktrees).

## 2. What the app's release needs

- **Secrets and variables.** The app's build reads the Apple signing and
  notarization secrets (`APPLE_CERTIFICATE_P12`, `APPLE_CERTIFICATE_PASSWORD`,
  `APPLE_SIGNING_IDENTITY`, and `APPLE_API_KEY_P8`, `APPLE_API_KEY_ID`,
  `APPLE_API_ISSUER_ID` or `APPLE_ID`, `APPLE_APP_SPECIFIC_PASSWORD`,
  `APPLE_TEAM_ID`), the updater signing key (`TAURI_SIGNING_PRIVATE_KEY`,
  optional `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`) and the
  `TAURI_UPDATER_PUBKEY` variable. A release's macOS build fails without the
  Apple secrets. App publishing fails before uploading assets if any expected
  platform lacks a uniquely matched updater artifact with a nonempty signature.
  See [gui/devdocs/distribution.md](../gui/devdocs/distribution.md).
- **Trying a change first.** *Run workflow* on *GUI distribution* (or
  `gh workflow run gui-distribution.yml --ref BRANCH`) without a tag builds
  unsigned Linux, Apple Silicon macOS, and Windows installers as run artifacts;
  the Install Lab can test them (section 3). The Intel macOS installer is built
  only for tagged release candidates and repairs of published releases.
- **The main site's deploy key.** The *App release watch* workflow updates
  the v6 row of `README.md` in
  [WGSExtract/wgsextract.github.io](https://github.com/WGSExtract/wgsextract.github.io)
  with `MAIN_SITE_DEPLOY_KEY`, a secret of the `main-site` environment (limit
  that environment to `main`). Without it the workflow warns and the row
  stays put. To set it up (the first two commands, once) or replace it:

  ```bash
  gh api -X PUT repos/WGSExtract/wgsextract-cli/environments/main-site -F 'deployment_branch_policy[protected_branches]=false' -F 'deployment_branch_policy[custom_branch_policies]=true'
  gh api -X POST repos/WGSExtract/wgsextract-cli/environments/main-site/deployment-branch-policies -f name=main -f type=branch
  ssh-keygen -t ed25519 -N "" -C "wgsextract-cli main-site" -f main-site-key
  gh repo deploy-key add main-site-key.pub -R WGSExtract/wgsextract.github.io --allow-write -t "wgsextract-cli release watch"
  gh secret set MAIN_SITE_DEPLOY_KEY --env main-site < main-site-key
  rm main-site-key main-site-key.pub
  ```

### Tags and earlier app releases

The app's releases up to v0.6.6 were made in the former
[gui-for-cli](https://github.com/WGSExtract/gui-for-cli/releases) repository
(also tagged `vX.Y.Z`, with the same numbers as the CLI release each bundled),
and stay there. From the first release after v0.6.6, the app has no tags or
releases of its own: it ships in this repository's `vX.Y.Z` release.

Apps up to v0.6.6 looked for updates in gui-for-cli's latest release. Only
developers had those builds, and releases no longer copy their `latest.json`
there, so those installs don't update themselves: install the current app
instead. Apps from v0.8.5 on update from this repository's latest release.

## 3. Proof it reached users

Once Release publishes, it starts *App release watch*
(`app_release_watch.yml`), which starts a full Install Lab run named
`Install Lab: app vX.Y.Z`: Linux, macOS and Windows, with the CLI from this
tree and with the CLI release the app pins, plus the negative controls. Its hourly
run catches a release published another way; to start it by hand:
`gh workflow run app_release_watch.yml`.

The **pinned** jobs are the ones that matter: they set up the app exactly as a
user's machine does, with the CLI release it bundles. The Windows app jobs only
collect evidence; **windows-judge** checks it (and the negative controls), so
the evidence the release works is the pinned jobs and windows-judge passing. See [install_testing.md](install_testing.md)
for what the lab checks, and for trying an app fix before releasing it
(`gh workflow run install_lab.yml -f app_run=<GUI distribution run id>`).

## Optional tool releases

Native tool builds are released separately from the CLI, as prereleases that
never become the latest release:

- **Windows tools** (`windows-tools-N`): Actions > Windows Tools > Run
  workflow. See [windows.md](windows.md).
- **macOS aligners** (`macos-aligners-N`): Actions > macOS Aligners > Run
  workflow builds without publishing. Qualify the exact downloaded packages,
  then use the reviewed-receipt [promotion workflow](macos-aligner-promotion.md).
  It promotes the Apple Silicon `wgse-bwa`, `wgse-bwa-mem2`,
  `wgse-bwa-mem3` and `wgse-minimap2` tarballs built from `native/` (see
  [native/README.md](../native/README.md)). The build also packages the same signed
  executables and notices as `osx-arm64` conda packages, except `wgse-bwa-mem2`.
  Keep that one out of the default environment: it can change automatic selection.
  Qualify and pin each tool separately. Start with `wgse-bwa` only, after its
  full-genome comparison passes. Leave `wgse-bwa-mem3` and `wgse-minimap2`
  out until each has passed its own comparison. Pin the published package with
  `python packaging/macos-aligners/pin.py macos-aligners-N wgse-bwa`, then run
  `pixi lock`. Check that only the corresponding `osx-arm64` entries change in
  `pixi.lock`, then test `pixi install --locked` in an empty prefix and repeat
  offline with a populated cache. To try packages before publishing them, give
  `pin.py` the folder of `.conda` files and `--manifest` with a copy of
  `pixi.toml`. It won't pin local files in the repository's own manifest.
  Each package carries its own version,
  printed by `--version`: bump its `WGSE_*_VERSION` in the corresponding
  `native/<aligner>/CMakeLists.txt` and, where present, its conda recipe when
  it changes.
- **Linux aligners** (`linux-aligners-N`): Actions > Linux Aligners > Run
  workflow. It publishes the `wgse-bwa` (x86-64 and ARM64), `wgse-bwa-mem3`
  and `wgse-minimap2` (x86-64) conda packages built from `native/` by
  `packaging/wgse-bwa`, `packaging/wgse-bwa-mem3` and `packaging/wgse-minimap2`,
  with their CUDA backends on x86-64. Bump `WGSE_BWA_VERSION` in
  `native/bwa/CMakeLists.txt`, `WGSE_BWA_MEM3_VERSION` in
  `native/bwa-mem3/CMakeLists.txt` or `WGSE_MINIMAP2_VERSION` in
  `native/minimap2/CMakeLists.txt` together with the recipe's `version`.
  Each aligner needs its own full-genome comparison before entering the default
  environment. Prefer bwa-mem3 in the default install wherever a published package
  has passed that qualification; do not treat wgse-bwa's comparison as bwa-mem3's.
  Linux x86-64 also needs a baseline-compatible package: linux-aligners-5 bwa-mem3
  requires x86-64-v3 and cannot solve in the default environment. Do not raise
  the default CPU baseline to install it. Its full-genome qualification is #3052.
  Linux ARM64 has no published wgse-bwa-mem3 package, and macos-aligners-18 has no
  conda assets. Keep bwa-mem3 unpinned until compatible publication and qualification.
  Generate locks on a Linux host and check that only the intended platform and
  aligner entries change.
- **Linux ARM64 LongPhase** (`linux-longphase-N`): Actions > Linux ARM64
  LongPhase > Run workflow. It builds and tests `packaging/longphase` on ARM64
  and publishes the conda package with `SHA256SUMS`. Follow the
  [package publication and relock steps](../packaging/longphase/README.md#publishing-linux-arm64)
  after qualification and publication approval. Other platforms are unchanged.
- **macOS DeepVariant** (`macos-deepvariant-N`): Actions > macOS DeepVariant >
  Run workflow. It publishes the Apple Silicon `wgse-deepvariant` tarball built
  from `native/deepvariant/` and its WGS weights converted from Google's image,
  with a `SHA256SUMS` (see
  [native/deepvariant/README.md](../native/deepvariant/README.md)). Bump
  `WGSE_DEEPVARIANT_VERSION` in `native/deepvariant/CMakeLists.txt` when the
  package changes, and keep `packaging/wgse-deepvariant/recipe.yaml` and
  `packaging/windows/recipes/wgse-deepvariant/recipe.yaml` at the same version.
  The standalone `native/deepvariant/windows/build.py` reads this CMake version;
  `tests/test_deepvariant_build_versions.py` checks that all build versions agree.
  Build and qualify the common patches together with the Windows patches before
  any Windows release. Run the [manual postprocess release gates](../native/deepvariant/README.md#postprocess-release-gates-042)
  before publication; installed-package smoke alone is not sufficient.
- **Linux DeepVariant** (`linux-deepvariant-N`): Actions > Linux DeepVariant >
  Run workflow. It publishes the Linux x86-64 `wgse-deepvariant` conda
  packages (CUDA and CPU-only call_variants) built from `native/deepvariant/`
  by `packaging/wgse-deepvariant`, and the WGS weights, with a `SHA256SUMS`.
  Bump `WGSE_DEEPVARIANT_VERSION`, the CMake project version, the recipe's
  `version` and the native README's exact install spec together. After the
  qualified package is published, point pixi.toml's `deepvariant` feature at
  the new CUDA package's URL and sha256 and run `pixi lock`; do not pin an
  unpublished build. Patch 0015 first appears in 0.4.2, not published 0.4.1.
  Run the [manual postprocess release gates](../native/deepvariant/README.md#postprocess-release-gates-042)
  before publication; installed-package smoke alone is not sufficient.
