# Supervisor handoff (mac-m1-pro) — started 2026-12-26 ~11:45 MST

Context: internet outage took lin-omarchy/lin-big-omarchy/minipc etc. offline for days. Owner: continue the queue on mac-m1-pro (label machine-macbook) and lin-zenbook (new label machine-lin-zenbook). All machine-lin-omarchy labels were removed from 22 open issues; machine-randy-mini (#1189) kept. #2779 is assigned to RandyHarr — skip.

## Release v0.18.0 (cut by RandyHarr, #3090) — preflight FAILED
- gui-tauri-installer.yml run 51989084596: stage uninstall-and-check-legacy-residue: uninstall exited 2 (partial: files kept).
- Cause hypothesis: #3080 hardened uninstall to keep files without Setup ownership markers; #3072 residue fixture plants marker-less fake runtimes.
- Diagnostic branch topic/rel018-uninstall-residue (worktree ../wt-rel018) records WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE; dispatched run 51992582284.
- Plan: fix as a single expedited PR; notify Randy on #3090 to rerun release.

## Accumulator
- batch/20261226-1215 (worktree ../wt-batch/20261226-1215) = main + orphan batch/20261224-1226 (DV 0.4.2 #3021/#3084/#3088, rgatk Experimental #3051, ARM64 memory #2977). Focused py tests: 272 passed.

## Implementers (wave 1)
- impl-3047 (opus-5.6) #3047; impl-2801 (sol) #2801; impl-3046 (opus) #3046; impl-2606 (opus) #2606 — Mac
- impl-dv-zen (astra) #3084/#3088 on zenbook; impl-2971-zen (sol) #2971 on zenbook

## Update ~13:10
- Residue fixture fixed (fe774575c, run 51993581653 residue stage green). Real product regression found: uninstall after real Setup partial (exit 10) -> filed #3095 (release blocker). impl-3095 (astra) iterating on topic/rel018-uninstall-residue with hosted dispatches; supervisor opens single expedited PR.
- Batch 20261226-1215 now has: orphan (DV 0.4.2, rgatk, ARM64 mem), #2801 (Part), #2971 (Part), DV #3084/#3088 read/write fixes (Part, 9b6a085e2). Needs independent review of DV patches before cut.
- Running: impl-3047, impl-3046, impl-2606, impl-3048, impl-3002 (Mac); impl-2977-zen, impl-3058-zen, impl-3067-zen (zenbook); impl-3095 (hosted Windows).
- Mac saturated (load ~25/10 cores): add new agents only for zenbook work.

## Update ~13:45
- Batch 20261226-1215 merged topics: orphan(DV0.4.2/rgatk/#2977 mem), #2801, #2971, #3084/#3088 DV, #3067, #3046 (reviewed+fixed), #2977, #3048, #2606 (reviewed+fixed), #2294, #3047 (reviewed+fixed), #3002, #2839, #3096 (Closes; reviewed), #2995, #2292 (ARM64 lever only).
- New issues filed: #3095 (release blocker), #3096 (fixed), #3097 (CI cache fingerprints).
- Running: impl-3095 (hosted Windows), impl-2297, impl-3071, impl-3097, impl-765, impl-2205 (Mac); impl-3043-zen, impl-3040-zen, impl-2290-zen (zenbook).
- Owner asks: publish macos-clair3-3 (#3002); #2292 native-build skip-on-unchanged-inputs (relaxes exact head) not started; #2839 remaining models await owner decisions.
- Cut batch ~15:15 (main moved: #3094 — merge origin/main into batch first).

## Update ~14:55
- PR #3098 (release blocker #3095): ready, CI running; watcher shellId watch-3098. Threads resolved. Randy notified on #3090 (needs new release cut after merge).
- PR #3101 = Batch #87 (batch/20261226-1215), draft; Copilot review requested. Then ci_capacity + ready + cert.
- Next accumulator batch/20261226-1420 (../wt-batch-1420): #1125, #3056, #2976 calls, #2904, #3099 (Closes), #3042.
- New issues: #3099 (fixed in 1420), #3100 (DV PON filter, open).
- Running: impl-2297, impl-3012, impl-3075 (Mac); impl-1432-zen, impl-2976-sort, impl-3076-zen (zenbook).
- After #3098 merges: start #3069 (uninstall junctions).
- Owner questions: publish macos-clair3-3 (#3002); compact bwa-mem3 package publish (#3056); #2186 four Y-STR decisions; #2205 A/B real-run mode; #2904 close with slices or wait for WGS run; #2292 native-build skip on unchanged inputs.

## Update ~15:25
- #3101 ready, watcher watch-3101. #3098 macOS lane re-running (lost runner), watcher watch-3098c.
- Pending merge into batch/20261226-1420 AFTER #3101 lands (they're based on batch 1215): topic/3087-dv-integrity (10615e792; closes #3100, Part of #3087), topic/3021-* (in progress).
- #3075 held for x86-64 parity (comment posted).
- also topic/3021-arm-native-cli (e2e492609) pending after #3101; expect conflicts 1420 vs main in scripts/_ci_select_cli_groups.py and commands/alignment/backends.py

## Update ~17:45
- MERGED: #3098 (release blocker; Randy told to recut as v0.18.1), #3101 Batch #87 (f780d6f25).
- batch/20261226-1420 (../wt-batch-1420) is being cut as Batch #88: 21 topics incl. #3087/#3100/#3021 cherry-picked (their old batch base was squashed). Lint/typecheck/notes/gitleaks pass. Batch reviews running (batch88-review-a astra, -b opus).
- New accumulator batch/20261226-1730 (../wt-batch-1730) from main for new topics.
- Held: #3075 (x86 parity), #2162 (licence decision, research-done).
- Running: impl-2952, impl-2951, impl-3073 (Mac/hosted); impl-2167-zen.
- Owner decisions also: #2997 accelerators research-done; #2165 "Clade Finder parity" criterion.
- Lesson: topics based on an unsquashed batch branch must be cherry-picked (range batch..topic) after that batch squash-lands.
- #3104 release blocker (v0.18.1 Install Lab: ~/.cache/wgsextract/tool-versions left by uninstall); impl-3104 working; Randy notified on #3102
- Lesson: both batches failed hosted ci-policy/selection tests that focused runs missed. Before marking a batch ready, run 'just certify' (generic layer on Apple silicon: lint, typing, ci-policy union) in the batch worktree.

## Update ~22:15
- MERGED: #3103 Batch #88 (d83433a21; closed #3099 #3100 #2164), #3106 (94f038277; closed #3104 v0.18.1 Install Lab blocker). Randy notified on #3102 to recut.
- #3107 Batch #89 (batch/20261226-1730): review + Copilot threads fixed/resolved; admission/ready/watch running (shell admit-3107).
- Accumulator batch/20261226-2115 (../wt-batch-2115): #2839 VariantPage, #3108 cancel event (closes), main merged.
- Running: impl-2297b (Mac), impl-3105-zen.
- New issues: #3108 (fixed in 2115).

## Update ~23:30
- MERGED #3107 Batch #89. batch/20261226-2115 now has #2839 VariantPage, #3108 (closes), #2297 spawn; main merged.
- Pending: #3105 rework (impl-3105-zen), #3047 red-green extension fixes (impl-3047b).

## Update ~00:15 (Dec 27)
- MERGED #3107 Batch #89 (fa15dc978). Randy has release PR #3109 (0.18.2) open.
- #3110 Batch #90 (batch/20261226-2115): ready flow running (shell admit-3110). Copilot doesn't start on big batch PRs; record local review instead.
- New accumulator batch/20261227-0005 (../wt-batch-0005).
- Running: impl-2292b-zen (batch preflight tool).

## Update ~04:30 (Dec 27) — compute + tool-call wins
- Owner asked: audit compute bottlenecks and slow tool calls; open ranked PRs labelled COMPUTE WINS / TOOL CALL WINS; then "merge these all into one batch PR".
- Batch PR #3130 (batch/compute-wins, worktree ../wt-batch-cw, head bb87b8054): 16 compute wins (individual drafts #3113–#3129 closed into it), 9 tool-call wins, interaction fixes, review fixes. #3122 withdrawn pending theontho/skill-dump#114 (fixed at efdff6bef, open for owner).
- Audits: out/compute-audit/{leases,sessions,ci-tests,toolcalls}-findings.md; umbrella issue #3112.
- Owner approvals needed before merge of #3130: collaborator /copilot-review (#3119 content; Randy too) and Linux-only CI-policy routing (#3118 content).
- Admission loops: admit-3110c (Batch #90), admit-3130 — both held while Release 0.18.2 preflight runs.

## 2026-12-27 ~11:20 PST — #3130 merged (827eb3ce8); test purge (#3135) in progress
- Purge evidence: out/test-purge/ (good-tests, ci-baseline, inventory, swarm verdicts, static candidates, junk-candidates.json, slow-targets.json, speed/pkg-*.json, ci-junit/)
- Swarm (98 haiku shards + 10 static judges): ~28 deletes, ~114 trims of 11,752 tests. Suite is not junk-heavy; CI time win = speeding slow tests (392 tests >=3s = 52% macOS test-seconds).
- Implementers running: purge-junk (wt-purge-junk), speed-0..5 (wt-purge-s0..s5), branches purge/*. Merge into one branch purge/batch for one PR.
- Mac 10x baseline: wt-batch-cw out/purge-before-mac (scratch/purge_baseline.sh), run1 822.6 s. Noisy (implementers share CPU) -> flake data; clean A/B timing on quiet Mac after.
- zenbook baseline cancelled (lease can't fit: 6 GB avail vs 4 GB reserve).

## 2026-12-27 ~20:40 PST — slop cleanup + bug fixing (#3141)
- Slop audit outputs: out/slop-audit/ (REPORT.md, merged-findings-adj.json, bugs-real.json, bugs-high.json)
- High bugs: issues #3142–#3153 (12 packages, fix/H*.json, brief fix-brief.md, astra implementers)
  - Done + merged into accumulator batch/20261227-1951 (wt-batch-slop): 3142,3143,3144,3145,3146,3147,3148,3150,3152
  - Running: 3149, 3151, 3153
  - #3145 H012-010 (clean_outputs restriction) parked needs-owner; question on issue
- Medium bugs: 31 packages in fix/med/M*.json (not yet dispatched / no issues yet)
- #3139: hosted macOS starved; self-cert via `just certify --remote macos-arm64 --remote-config ~/.config/wgsextract-certify/hosts.toml --platform-only` (localhost alias, owner approved) waiting on memory (shell cert-3139b); off-peak hosted rerun shell rerun-3139-late.
