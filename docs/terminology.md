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
hg38. They differ in chromosome naming, the mitochondrial sequence and other
details. Never present them as synonyms, for example *GRCh37 (hg19)* or
*GRCh37/hg19*. Name the exact model in use, or the major build when only the
coordinates matter.

A human reference model has four parts (from Randy Harr's
[Human Genome Reference Models](https://bit.ly/Human_Genome_Reference_Models);
its Table 1 lists the major tags):

- **Major build:** coordinate-accurate and unique, e.g. 37, 38, T2T-CHM13,
  T2T-HG002. Use this when only positions matter.
- **Minor class:** accurate for the sequence values, e.g. HGnnm, 1Knn, EBIxx,
  NCBIxx.
- **Mitochondrial model:** Yoruba for build 19 and lower, rCRS for build 36
  and higher.
- **Chromosome naming convention** (the suffix): `h` for UCSC/HGP (`chrN`),
  `g` for EBI/GRCh (numeric), and so on.

When a message only needs the build, say *build 37* or *GRCh37*. When the
exact model matters (a mismatch, a download, a conversion), name the model
the tool detected.

## How to apply

- Check new or changed user-facing text against these rules and the
  [AI-isms ban list](ai-isms.md) before committing.
- When you find a term that breaks a rule, fix it everywhere it appears in
  the same change, not just in the line you touched.
- When an owner or Randy agrees a new term or bans one, add a row here (or to
  the ban list) in the same PR that applies it. Rules here are short
  instructions; add a sentence on how to think about it only when it's
  subtle.
