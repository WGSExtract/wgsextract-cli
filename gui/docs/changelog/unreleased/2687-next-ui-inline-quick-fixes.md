## Added

- Front Person page calculation cards (**Find Y-DNA**, **Find mtDNA**, **Estimate Mixture**, and **Calculate coverage**) now offer inline **Review download and run…** prompts for missing analysis or catalog reference data, inline online-only file confirmation, folder-allowance auto-retry, and one-click inline index/sort/compress repairs.
- Guided and tool preflight panels and Library **Review fix** dialogs now include inline one-click repair actions alongside tool links, with automatic preflight recheck after in-place index repairs.

## Fixed

- Library **Review fix** and **AddIndex** now offer **Rebuild index…** for files with stale indexes (`index: "stale"`) and support BCF files, uncompressed FASTQs, and blocked index repairs without dead-end rows.
- Batch **Ancestry proportions** and resource-backed batch analyses now resolve missing public data through the unified Batch Sheet consent flow instead of blocking every selected person.
- Yleaf preflight, `ref status`, and `tools needs` now recognize verified pre-#2676 version-keyed Y-tree folders and report only genuinely missing or mismatched modules.
