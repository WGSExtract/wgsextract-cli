# Terminology rules

These rules decide the words WGS Extract shows to people: desktop app text,
CLI help and messages, reports, docs and the website. Agents follow them when
writing or reviewing any user-facing text. The companion
[AI-isms ban list](ai-isms.md) covers phrasing to avoid.

If a term in the product looks odd, assume an AI invented it rather than an
owner choosing it, and check it against these rules before keeping it.
Randy Harr's experience of what genetic genealogists and testers actually say
is the tie-breaker for genealogy and reference-genome wording.

## Principles

1. **Plain words first.** Use terms someone outside the field would
   understand, especially on everyday, front-line features.
2. **Use the established term when there is one.** Don't invent a new term
   when the field or market already has a popular one, unless that term is
   jargon (such as *admixture*). If all the field has is jargon, that's a
   sign a plain new phrase is needed.
3. **Both is fine.** A plain term with the established one in brackets, such
   as **Ancestral Roots (Admixture)**, is good where people search for the
   technical word.
4. **One concept, one term.** Use the same term everywhere: app, CLI, docs
   and reports. Don't call it *Ancestral Roots* in one place and *ancestral
   divisions* in another. Add new agreed terms to the table below.
5. **Specialist features use industry terms.** For features only specialists
   use (methylation, variant calling, BQSR, coverage), use the standard
   technical term.
6. **Accuracy beats familiarity.** Don't merge two things people commonly
   conflate when they differ, such as GRCh37 and hg19 (see
   [Reference genomes](#reference-genomes)).

## Agreed terms

| Use | Instead of | Notes |
| --- | --- | --- |
| **microarray** test, microarray file | kit, DNA kit, DNA-test kit, autosomal test | Consumer genotyping-chip tests such as 23andMe, AncestryDNA, MyHeritage and FTDNA Family Finder. This rule applies to generic wording, not established vendor or format names or literal inputs such as `--kit`. The chips carry more than autosomal markers; vendors strip or use only some of them. *RAW file* or *raw data file* is fine for the downloaded file. Biologists' *genotyping chip* or *genotyping test* is accurate but less familiar; use it only in specialist text. |
| **Ancestral Roots (Admixture)** | Proportions, ancestry proportions, ancestral divisions | The feature name. Call the result the *mixture* (from admixture), not *proportion* or *proportions*. Use those terms elsewhere when they are scientifically accurate. |

Decided 2026-12-08: the New UI says *microarray files* for its export page
and files, matching the CLI, rather than *DNA-test files*. This can be revisited
later.

## Reference genomes

GRCh37 and hg19 are **not** the same reference, and neither are GRCh38 and
hg38. They differ in N regions, chromosome naming, the mitochondrial sequence
and other details. Never present them as synonyms, for example *GRCh37 (hg19)*
or *GRCh37/hg19*.

**Do not use `GRCh` or `HG` as a major build designation** anywhere in the CLI,
desktop UIs, reports, or CSV exports. `HG38` and `GRCh38` (and `hg19` /
`GRCh37`, `hg18` / `NCBI36`) are specific **reference model** designators that
imply different N regions and other model-specific properties — not coordinate
builds. Identify major builds only as **Build 36** (`36`), **Build 37** (`37`),
**Build 38** (`38`), **T2T CHM13**, or other T2T builds such as **T2T PR1** and
**T2T HG002**.

Note on **Build 18** and **Build 19**: these may look like aliases for Build 36
and Build 37 from the historical transition (UCSC/Human Genome Project HG1–19,
NCBI 33–36, then GRCh 37–38). However, `18` and `19` break the rule that each
unique major build number has unique chromosome lengths: they are strictly used
for filenames and reference models that include the **Yoruba** mitochondrial
model instead of the **rCRS** mitochondrial model (which has a different
length). Because the distinction includes the mitochondrial sequence, not just
autosomal chromosome lengths, never treat `18`/`19` as general major build
labels.

A human reference model has four parts (from Randy Harr's
[Human Genome Reference Models](https://bit.ly/Human_Genome_Reference_Models);
its Table 1 lists the major tags):

- **Major build:** coordinate-accurate and unique, e.g. Build 36 (36),
  Build 37 (37), Build 38 (38), T2T CHM13, T2T PR1, T2T HG002. Use this
  whenever only coordinates / major build matter (never `GRCh37`, `GRCh38`,
  `hg19`, or `hg38`).
- **Minor class:** accurate for the sequence values, e.g. HGnnm, 1Knn, EBIxx,
  NCBIxx.
- **Mitochondrial model:** Yoruba for hg19/hg18 and lower, rCRS for build 36
  and higher.
- **Chromosome naming convention** (the suffix): `h` for UCSC/HGP (`chrN`),
  `g` for EBI/GRCh (numeric), and so on.

When a message only needs the coordinate build, say **Build 37** / **Build 38**
(or **37** / **38**) or the T2T build name (e.g. **T2T CHM13**, **T2T PR1**).
When the exact reference model matters (a mismatch, a download, a conversion),
name the exact model the tool detected.

## How to apply

- Check new or changed user-facing text against these rules and the
  [AI-isms ban list](ai-isms.md) before committing.
- When you find a term that breaks a rule, fix it everywhere it appears in
  the same change, not just in the line you touched.
- When an owner or Randy agrees a new term or bans one, add a row here (or to
  the ban list) in the same PR that applies it. Rules here are short
  instructions; add a sentence on how to think about it only when it's
  subtle.

## Automated check and periodic re-audit

`scripts/check_terminology.py` enforces the mechanically checkable rules from
this file and [AI-isms ban list](ai-isms.md) across GUI locale tables
(English by default), CLI help and API descriptions, user docs and website
sources.

```sh
python scripts/check_terminology.py                 # ratchet check (used by lint and pre-commit)
python scripts/check_terminology.py --report        # counts by rule and top offending files
python scripts/check_terminology.py --report --all-locales  # include de, fr and pt-BR locales
```

- Reviewed exceptions live in `scripts/check_terminology_allowlist.json`,
  each with a `reason`. Add an entry only when a match is legitimate, such
  as a physical cheek-swab kit, a lab kit ID, or a technical glossary entry.
- The ratchet baseline lives in `scripts/check_terminology_baseline.json`.
  CI fails on any new violation above the baseline and on any stale allowance
  whose count has dropped, so the baseline only shrinks. After cleaning up
  existing text, run `python scripts/check_terminology.py --update-baseline`
  and commit the smaller baseline.

### Periodic re-audit

Regex rules only catch known terms. Monthly or before each release:

1. Run `python scripts/check_terminology.py --report --all-locales` to review
   remaining baseline counts and check translations.
2. Sample recent user-facing additions (new GUI pages, CLI help, release
   guides and website pages) against Principles 1 to 6 above and the
   judgment-only patterns in [AI-isms ban list](ai-isms.md) (hints that repeat
   their button, decorative status badges, placeholder telemetry and eyebrow
   labels).
3. Fix what you find, lower `scripts/check_terminology_baseline.json`, and add
   any newly spotted banned phrase to the table and rule block in the same PR.

<details>
<summary>Machine-readable lint rules</summary>

```json terminology-rules
[
  {
    "id": "ancestry-proportion",
    "pattern": "\\bproportions?\\b",
    "ignore_case": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "context_pattern": "(?:ancestr|admix|k=\\d+|roots|heritage|ethnic|herkunft|ascendance|ancestralidade)",
    "replacement": "Ancestral Roots (Admixture); use 'mixture' for the result",
    "note": "Only flagged in ancestry/admixture context; scientific uses elsewhere are allowed."
  },
  {
    "id": "ancestral-divisions",
    "pattern": "\\bancestral\\s+divisions?\\b",
    "ignore_case": true,
    "english_only": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "replacement": "Ancestral Roots (Admixture)"
  },
  {
    "id": "generic-kit",
    "pattern": "(?<![-\\w])\\bkits?\\b(?![-\\w])",
    "ignore_case": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "exclude_patterns": [
      "--kits?\\b",
      "\\bDNA\\s+Kit\\s+Studio\\b",
      "\\bY-STR\\s+Kit\\b",
      "\\bkit\\s+de\\s+ferramentas\\b"
    ],
    "replacement": "microarray test or microarray file",
    "note": "Keep vendor product names, format names such as CombinedKit, and literal inputs such as --kit."
  },
  {
    "id": "autosomal-test",
    "pattern": "\\bautosomal(?:\\s+DNA)?\\s+tests?\\b",
    "ignore_case": true,
    "english_only": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "replacement": "microarray test"
  },
  {
    "id": "dna-test-files",
    "pattern": "\\bDNA[- ]test\\s+files?\\b",
    "ignore_case": true,
    "english_only": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "replacement": "microarray files"
  },
  {
    "id": "reference-build-conflation",
    "pattern": "\\b(?:GRCh37\\s*(?:\\(\\s*hg19\\s*\\)|/\\s*hg19\\b)|hg19\\s*(?:\\(\\s*GRCh37\\s*\\)|/\\s*GRCh37\\b)|GRCh38\\s*(?:\\(\\s*hg38\\s*\\)|/\\s*hg38\\b)|hg38\\s*(?:\\(\\s*GRCh38\\s*\\)|/\\s*GRCh38\\b))",
    "ignore_case": true,
    "scopes": ["gui-strings", "cli-help", "docs", "site"],
    "replacement": "the exact reference model, or the major build (e.g. build 37 or GRCh37)"
  }
]
```

</details>
