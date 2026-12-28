(AI): 15 high-severity bugs in build and qualification scripts (part 2), found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `scripts/build_microarray_rsid_map.py:45` The history builder omits rsIDs found only in delta-coded templates.
   - Trigger: Include a delta insertion +rs123 in an additional template root where that withdrawn ID occurs nowhere else and is not visited from another ID.
   - Impact: The census ignores the leading plus field and the history subset lacks the withdrawal record.
2. `scripts/build_panel_annotations.py:236` The T2T panel asset labels unchanged rCRS intervals as CHM13 chromosome coordinates.
   - Trigger: Request an unpadded MT-ND1 BED on original CHM13v2.0 using health panel bed.
   - Impact: The equal chrM lengths bypass the fallback, so the BED uses rCRS positions despite the different circular origin and indels.
3. `scripts/build_prebuilt_indexes.py:170` Concurrent builds of the same output can share and truncate a staging file.
   - Trigger: Run two sidecar builds concurrently with the same final name and out directory but different local input revisions.
   - Impact: Both truncate and write the same staging inode, allowing a writer to alter the published bundle after the other renames it.
4. `scripts/build_theytree_tree.py:128` FASTA audit can use a non-Y sequence or concatenate recognized records
   - Trigger: Pass --t2t-fasta a whole assembly with chromosome 1 first and Y named NC_060948.1.
   - Impact: The audit falls back to chromosome 1 and can incorrectly reject or reverse valid Y alleles.
5. `scripts/build_theytree_tree.py:663` Structured insertions skip the text parser's allele validation
   - Trigger: Build an rCRS-rooted mtDNA snapshot with a child mutation containing pos 5 and type INS but no alt.
   - Impact: The builder emits invalid 5.1 notation into the tree and weights without an inserted sequence.
6. `scripts/build_theytree_tree.py:685` Reversed deletion ranges silently erase mutations
   - Trigger: Include 8283-8281d on a child edge of an mtDNA snapshot.
   - Impact: The empty ascending range silently removes the deletion from the published tree.
7. `scripts/build_theytree_tree.py:926` Bundle construction can pair a replacement FASTA with obsolete support files
   - Trigger: Supply support files with an indexed FASTA and override it with --rcrs-fasta using a different header and wrapping.
   - Impact: The bundle contains stale sequence names and byte offsets alongside the replacement reference, which can produce incorrect indexed reads.
8. `scripts/build_ystr_panel.py:632` Combining overlapping tracts can shorten their union
   - Trigger: Build with a cached STRBase assembly defining two sum-marker cores whose widened intervals are [100,150) and [120,140).
   - Impact: The merge replaces the previous end with 140 and drops ten bases from the measured locus.
9. `scripts/bwa_mem3_qualification.py:358` The full call pass and truth scoring have different default chromosome scopes
   - Trigger: Run full qualification without --region on a reference and truth BED/VCF covering chrX as well as the autosomes.
   - Impact: The assessed scope includes chrX while calling stops at chr22, falsely depressing reported recall.
10. `scripts/bwa_mem3_qualification.py:645` Qualification receipts do not cover indexes actually used during truth scoring
   - Trigger: Change a FASTA index contig length between slice and full qualification without changing the FASTA or pinned files.
   - Impact: The same input receipt passes while the modified index changes the scored scope and can silently omit truth sites.
11. `scripts/ci_cache_replay.py:57` Cache replay adopts and removes worktrees that the current invocation did not create.
   - Trigger: Run replay with a previously interrupted replay worktree containing uncommitted edits under scratch/cache-replay-trees.
   - Impact: Unconditional force removal in finally destroys edits in worktrees the invocation did not create.
12. `scripts/clean_outputs.py:55` Explicit cleanup targets need not be ignored or scratch directories.
   - Trigger: Pass src as an explicit target to pixi run clean.
   - Impact: The repository containment check permits the source directory and rmtree removes tracked files and local edits.
13. `scripts/installlab/docker_machine.py:63` A failed Docker launch can remove a container the lab did not create.
   - Trigger: A Linux lab run randomly picks the same eight-hex suffix as an existing live lab container and docker run refuses the name collision.
   - Impact: Unconditional destroy can change ownership of the other run's results and force-remove its container, losing its writable layer.
14. `scripts/pgs_reference/package.py:240` NaN sums pass the base-reference identity check
   - Trigger: Run package --base with a NaN in one training row of the shared score correction and a mismatched training sample elsewhere.
   - Impact: The maximum difference is NaN, so the identity check passes and rebuilt scores can be packaged against the wrong sample identities.
15. `uninstall.sh:354` One environment's metadata can mark unverified sibling environments as owned.
   - Trigger: Uninstall with detached environments linked to a project containing one matching default environment and a sibling lacking conda-meta/pixi.
   - Impact: The metadata glob skips the sibling and the uninstaller deletes the entire project directory including the unverified environment.