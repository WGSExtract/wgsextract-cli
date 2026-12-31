# Exact macOS aligner promotion

The build and promotion workflows have separate jobs. `macos_aligners.yml`
only builds and tests; release preflight still uses that workflow. The manual
`macos_aligner_promotion.yml` workflow publishes already-qualified bytes and
never invokes a compiler, package builder, package installer or native executable.
It does not change pins, CLI defaults or qualification requirements.

## Permissions and separate release approval

The validation job uses **`actions: read`**, in addition to `contents: read`,
to inspect a prior run and download its artifact. This permission is confined to
validation. The publication job retains only `contents: write`, as the former
macOS aligner publisher did. There are no repository settings changes or new
secrets. Workflow permissions do not authorize a dispatch or release; candidate
qualification and explicit release approval remain separate.

## Candidate and reviewed receipt

1. For #3247, create a **new `main` build after the #3248 correction lands**;
   do not qualify or promote a pre-correction family. MEM2 0.5.5 has a proven
   path-limit defect. The #3248 correction bumps it to 0.5.6 and runs the MEM2
   path gate before packaging. Review the candidate source and require its
   receipt to name `wgse-bwa-mem2-0.5.6-macos-arm64.tar.gz` (or a subsequently
   reviewed corrected version). The retained December `v0.18.2` tag build is
   ineligible, regardless of its BWA qualification. The promotion workflow
   does not infer the correction from a version string; reviewers must verify
   that the source includes the fix and that the new build passed its gates.
   Build without publishing. Retain the successful run ID and attempt, source SHA, artifact ID, GitHub
   artifact SHA-256 and downloaded ZIP SHA-256. They must agree. Only the
   canonical repository's successful `macos_aligners.yml` `workflow_dispatch`
   on `main` is eligible. Source must be an ancestor of the promotion's reviewed
   main SHA. Tag/branch builds, forks, failed runs, expired artifacts and artifacts
   left over from an earlier attempt are not accepted. Historical artifacts
   without GitHub's digest metadata are not accepted.
2. Download the candidate once and retain all seven packages unchanged. Hash
   each package and the extracted executables. Verify the BWA conda and tarball
   executables agree. Run the downloaded-conda path gate on Apple silicon and
   the required full-genome comparison on CPU **and** Metal against stock BWA.
   Record input identities, CLI/configuration, actual executable/backend, commands,
   results and executable SHA-256. Follow the existing slice, host-space and
   resource requirements. None of these checks is performed by promotion.
3. Obtain owner approval covering the source, exact artifact/packages, all four
   tools, release tag and release notes. A BWA comparison does not qualify MEM2,
   MEM3 or minimap2. Disclose MEM2 0.5.5's known path-limit defect and identify
   the corrected candidate's actual gate evidence; do not describe 0.5.5 as
   merely untested. This full-family publication must include the correction,
   even though the BWA defect is independent. Preserve #3067's distinction
   between scientific qualification and delivery.
4. Submit a JSON receipt under `packaging/macos-aligners/promotions/` in a reviewed
   PR. Do not edit the candidate packages. No receipt authorizing publication is
   included with the workflow implementation. Required fields:

   | Field | Value |
   | --- | --- |
   | `schema` | Integer `1` |
   | `repository` | `WGSExtract/wgsextract-cli` |
   | `tag` | Approved unused `macos-aligners-N` |
   | `source_sha` | Full build commit SHA |
   | `run_id`, `run_attempt`, `artifact_id` | Positive integer GitHub identifiers |
   | `artifact_sha256` | SHA-256 of the exact downloaded Actions ZIP |
   | `packages` | Object mapping all seven flat package filenames to SHA-256 |
   | `release_notes` | Reviewed family notes, including qualification limitations |
   | `qualification` | Object with the fields below |

   `qualification` includes `bwa_conda_sha256` (must equal that package's approved
   digest), `bwa_executable_sha256`, and HTTPS evidence references named
   `cpu_comparison`, `metal_comparison`, `conda_path_gate`, and `owner_approval`.
   Reviewers must check that each referenced result covers the same conda package
   and executable, and that the owner's approval covers this receipt. These
   references are reviewed attestations, not machine-verified scientific results;
   accepting a URL does not establish a passing comparison. Keep private data
   out of receipts and release notes; qualification references will be public.
   Promotion checks `bwa_executable_sha256` against the single regular
   `bin/wgse-bwa` member in the approved tarball, without extracting or executing
   it. The conda-to-tarball executable equality remains a reviewed qualification
   check, not an automated conda extraction. Standard upstream-version, CPU/
   experimental-Metal context and a source-pinned usage/licence link are added
   automatically before the receipt's release-specific notes.

## Promotion and trust boundaries

After the receipt lands and dispatch is explicitly authorized, select `main` in
**macOS Aligner Promotion** and supply the receipt's repository-relative path.
The workflow reads code and receipt from the same immutable dispatch SHA. It
cannot use an approval from an arbitrary URL, artifact or unreviewed branch.
The build archive contains data only: no code from it is checked out or executed.

The read-only job validates the run's repository, head repository, workflow ID
and path, source SHA, main branch, successful conclusion and attempt. It checks
artifact ID/name, source/run linkage, expiry, creation within that attempt and
GitHub's digest against the receipt. It then verifies the downloaded ZIP digest
before reading its exact flat package set. Extra entries, duplicate entries,
path traversal and package hash differences fail. Files are copied as bytes,
not extracted with archive-provided paths or permissions.

Only those verified packages cross the same-run artifact handoff. The write job
checks the exact set, every package hash and the tarball BWA executable hash
again against its own checkout's receipt.
It does not read artifacts from another run or execute anything from packages.
Both jobs check that the release/tag and every filename are unused; publication
rechecks immediately before creation. Publication uses the **build source SHA**,
not the later receipt commit, as tag target. Notes record the run/attempt, source,
artifact digest, approval revision, qualification references and package hashes.
The tag is created with the create-only ref API, then publication uses
`--verify-tag`: an intervening tag collision fails rather than selecting a
different source. A failure after tag creation leaves it for explicit owner
recovery; rerunning does not overwrite it. The result remains a prerelease with `--latest=false`. There is no update,
clobber or overwrite path. Promotion jobs are serialized; unrelated publishers
must not race the unused-name check, which is not a transactional GitHub lock.

### Older source tags and token limitations

GitHub's official [Create a reference API documentation](https://docs.github.com/en/rest/git/refs#create-a-reference)
lists two fine-grained permission sets: `Contents: write`, or `Contents: write`
with `Workflows: write`. It does **not** specify there which older source commits
require the second set. The official [workflow permissions reference](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#permissions)
does not offer `workflows: write` for `GITHUB_TOKEN`. Consequently these docs do
not establish that every ancestor commit can be tagged by this workflow; nor
do they establish that every older commit fails. Workflow-file differences at
the candidate SHA remain a publication qualification risk, not a confirmed
failure on this repository. No live tag creation was attempted to resolve it.

Keep the existing fail-closed behavior: any create-ref permission error stops
before release creation. Do not broaden permissions, substitute another token,
retarget the tag to newer source, or accept a manually created tag. Existing
tags are still refused. Any fallback requires a separately reviewed owner
change; none is supplied here. Resolve this limitation before authorizing the
first real promotion, without treating permission approval as release approval.

After publication, verify downloaded release bytes and executable hashes against
this evidence. Repeat the applicable published/installed-copy checks from the
release plan. Any later BWA-only pin remains a separate reviewed change and must
state the CLI's automatic CPU/Metal selection implications. Publication is not
proof that the fix is pinned or shipped in a CLI release.

## Local review and stop point

The regression suite uses synthetic ZIPs, mocked GitHub metadata and a mocked
publication subprocess; it neither builds native tools nor contacts GitHub.
It covers trusted source identity, failed/fork/branch runs, stale attempts,
artifact and package tampering, unsafe ZIP entries, release collisions and the
same-run publication boundary. Run:

```sh
pixi run --locked -e dev pytest tests/test_macos_aligner_promotion.py tests/test_publish_native_release.py
pixi run --locked -e dev python scripts/validate_github_actions.py
pixi run --locked -e dev python scripts/run_actionlint.py
```

Independent review, release approval and hosted workflow qualification are
still required. Do not dispatch merely to test this diff. No release, tag, pin,
package version or native-code change is part of this implementation.
