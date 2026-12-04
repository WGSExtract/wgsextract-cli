# Process rule ledger

The owner approved the initial decisions on 2026-11-27. Dates and costs come from the
[process-rule audit (#1633)](https://github.com/WGSExtract/wgsextract-cli/issues/1633)
and the [final-head certification research (#1632)](https://github.com/WGSExtract/wgsextract-cli/issues/1632).
Costs are historical observations or proxies, not additive. “No incident found”
means none in the audited history. Introduction dates are in 2026.

| Rule | Introduced or revised | Incident or measured risk | Cost | Keep, narrow or drop | Review date |
|---|---|---|---|---|---|
| Generic and OS certification before readiness, including review rounds | Nov 15 `28c8e527d`; Nov 22 `7756524fc`, `f0f57cee2` | [Queue starvation (#1373)](https://github.com/WGSExtract/wgsextract-cli/issues/1373) supports admission; [Windows reset (#1297)](https://github.com/WGSExtract/wgsextract-cli/issues/1297) and [macOS OpenMP (#1264)](https://github.com/WGSExtract/wgsextract-cli/pull/1264) support native evidence | 201 superseded certs in volume audit; 190 busy refusals in 310 controller attempts | **Narrow:** routed layers, settled head; unavailable → hosted | 2026-12-10 |
| Trusted writer certificates on exact head | Nov 15 `28c8e527d`, `e708bdcf5` | Wrong SHA/platform can suppress required tests; [missing inputs (#952)](https://github.com/WGSExtract/wgsextract-cli/pull/952) | Check status and provenance; marginal time not isolated | **Keep:** never carry statuses forward | 2027-01-15 |
| Ready `required` and independent merged-tree smoke | Nov 13 `d9c5069b6`; Nov 15 `b6af44ec8`; Nov 24–25 `beeb029d5`, `50dd6b24b` | [Area failures bypassed (#950)](https://github.com/WGSExtract/wgsextract-cli/pull/950); 30 of 535 audited merge-group runs failed, not all product faults | 67 queue runner-min/PR mean in the pre-cutover audit, not the current smoke cost | **Keep:** no PR certificate reuse in the queue | 2027-01-15 |
| Capacity check and serialized owner admission | Nov 22 `7756524fc`; Dec 3 (owner Q34) | [Queue starvation (#1373)](https://github.com/WGSExtract/wgsextract-cli/issues/1373) and [overbroad priority hold (#1545)](https://github.com/WGSExtract/wgsextract-cli/pull/1545); Q34: ~13 open PRs, 0 jobs waiting while hosted runners were idle | >35 min observed admission wait with four valid layers; collaborator waits up to 88 min/job in the old regime | **Narrow:** raise the ready-matrix limit from four to six; defer admission for priority PR and merge-group jobs only when queued for a runner | 2026-12-10 |
| Independent agent and Copilot review plus broad local gate on low-risk changes | Nov 3 `23bd60db0`; Nov 14 `498cde277`, `1ade9c833`, `78fc6ca3e`; Nov 22 `f0f57cee2` | Independent review caught fixture handoff defects; no evidence a second reviewer helps trivial nav/prose | [Old prose CI (#757)](https://github.com/WGSExtract/wgsextract-cli/issues/757) ~125 runner-min/push; current docs lane <1–3 min; duplicate review unmeasured | **Narrow:** one review with scoped lint, secret and freshness checks for trivial site/docs; retain stronger review for policy, contracts and product risk | 2026-12-10 |
| Broad test repetition at PR, queue and main | May 2 `35f7ba8d4` onward; relaxed Nov 24–25 `beeb029d5`, `84458fcd7`, `50dd6b24b` | [Installer defects (#79)](https://github.com/WGSExtract/wgsextract-cli/pull/79) justify platform/release coverage; 11,207 Ubuntu and 12,261 Windows repeated test files from PR to queue in a 50-PR audit | Pre-cutover means: 259 PR-area and 67 queue runner-min/PR, not all removable | **Keep** current affected, merged-tree, nightly and exact-tag release split; no blanket runs | 2027-01-15 |
| `research-first` and explicit approval | Nov 3 `23bd60db0`; Nov 14 `5edb8f90f` | No breakage cited for routine approvals in [supervisor queue (#362)](https://github.com/WGSExtract/wgsextract-cli/pull/362) or [research status (#828)](https://github.com/WGSExtract/wgsextract-cli/pull/828) | 13.2 h across 34 fleet-wide blocking questions; not isolated by label | **Narrow:** owner-requested reviews and materially irreversible, scientific or disputed decisions; otherwise proceed with a stated default | 2026-12-10 |
| Blanket whole-host or GPU-exclusive reservation | Practice; narrower GPU lock introduced Nov 6 `5266ba6` | CPU timing held GPU reservation; certification waited 16h23m to run 24m | 16h23m observed delay; Mac reservation also triggered repeat prepares | **Drop** blanket use; lock only the resource and phase that need isolation | 2026-12-10 |
| Long-run slice, alert and off-slot handoff | Nov 11 `6876b6b41`; Nov 22 `fdda5f234` | [Lost long runs (#431)](https://github.com/WGSExtract/wgsextract-cli/issues/431): ~9 h lost to memory/disk; a fast failure unnoticed for ~6 h | A 1–2% slice and one alert smoke; 142 model-tool-hours of polling overall are not the rule's cost | **Keep** sizing, checkpoints, alerts and watcher ownership; automate handoff | 2027-01-15 |
| Go silent when nothing is immediately eligible | Practice, not a gate; queue rules Nov 3 `23bd60db0` | Nov 11 idle gap; 49 owner-resumed gaps in postmortem | 23 h for the observed gap; not all 155 h of gaps attributable | **Drop** that interpretation; continue eligible work, gather bounded evidence or wait on an idle event; respect real holds | 2026-12-10 |
| Repeat failed runs or downloads unchanged | Bounded transient recovery Oct 19 `d2cfcfd51`, `10f00868e`; extra repeats were practice | [WSL delay (#84)](https://github.com/WGSExtract/wgsextract-cli/pull/84), [lost runner (#89)](https://github.com/WGSExtract/wgsextract-cli/pull/89); full-panel verification repeated three times | ~5 h on panel repeats; ~410 extra runner-hours across mixed causes in broad audit | **Narrow:** recover transient failures; after two identical failures, diagnose or change method | 2026-12-10 |
| Blocking size and test-style gates | Nov 17 `8b156e477`; Nov 25 `af7102b25` | Test-volume audit supports cheaper, higher-signal tests, not blocking for style; the separate size ratchet hit 802/800 after a merge | One observed rejected merged tree; catches and friction from style gating not measured | **Narrow:** scope to new code; measure before expanding, prefer advisory when benefit is unmeasured | 2027-01-15 |
| Automatic agent RAM ceilings; team size by measured headroom | Dec 3 (#2011) | [Runaway browser test (#2011)](https://github.com/WGSExtract/wgsextract-cli/issues/2011): 8 h OOM lock-up and a hard reset | None per command; agent CLIs start in a capped systemd slice | **Keep**; review ceiling kills and idle capacity | 2027-01-15 |
| Trust, endorsement and no implicit networking | Nov 3 `f1bab8af5`; Nov 16 `1c5459158` | Untrusted instructions, silent reference fetch or sample disclosure are concrete risks even without an incident | Permission/opt-in check; no independent timing | **Keep:** routing may not weaken authority or consent | 2027-01-15 |

New gates need an owner, an incident or concrete threat model, a measurable
cost, narrow scope and a dated keep/narrow/drop review. At the first review,
compare approval wait-hours, trivial review rounds, stale certification
attempts and runner minutes, fallback rates, ready-to-runner p50/p90, and
missed regressions by area. Separate genuine late fixes from routine
supersession; the target for the latter is under 5% of attempts. Keep safety
gates until an owner approves a replacement.

### Agent instruction exposure

The [agent-text audit (#2068)](https://github.com/WGSExtract/wgsextract-cli/issues/2068)
compared full, domain-only and minimal default context in a blinded local CLI
replay. Median scores were 4, 3 and 3 out of 10; the larger sets missed the
pre-registered two-point threshold. Use brief default guidance and load
[operating policy](agent_operations.md) only for the relevant work. This does
not repeal access, privacy, compatibility, readiness or merge policy. The
owner is theontho; review on 2027-01-15 with a workflow or GUI replay before
extending the conclusion beyond local CLI work. Pre-registration SHA-256:
`9eebfee4496816ad9284255054df3837e6ad1361f5e6692b862d6a0bfdb0fbdb`.
