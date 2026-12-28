(AI): 15 high-severity bugs in core modules (part 2), found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `src/wgsextract_cli/core/gnomad_sv.py:428` A completion stamp authenticates the source identifier, not the derived part accepted on resume.
   - Trigger: Resume gnomAD SV installation after a completed part loses data but remains valid BGZF with its original source stamp.
   - Impact: The source-only check accepts the shortened part and the final receipt can certify a table missing variants.
2. `src/wgsextract_cli/core/mt_closest_vcf.py:104` Out-of-range AF/VAF values are accepted as homoplasmic evidence
   - Trigger: Run mtDNA closest matching on a passing 0/1 record with AF 1.2, AD 50,50 and DP 100.
   - Impact: The out-of-range fraction supersedes read counts and becomes a homoplasmic event instead of mixed evidence.
3. `src/wgsextract_cli/core/mt_heteroplasmy.py:184` A partially missing genotype is treated as an ALT call
   - Trigger: Load saved mutserve evidence with a PASS ./1 genotype, AF 0.99, DP 100 and matching read evidence at a reviewed site.
   - Impact: The parser skips the missing allele and the report can accept a homoplasmic call while the count logic treats the dot as a distinct allele.
4. `src/wgsextract_cli/core/roh_af.py:155` A declared population build can mask contradictory contig lengths.
   - Trigger: Run ancestry roh on hg38 with --af-build hg38 and an INFO/AF VCF declaring hg19 chr1 and hg38 chr2 lengths.
   - Impact: Only the sample gets the mixed-autosome checks, so the declared AF build can admit incompatible frequency coordinates into ROH inference.
5. `src/wgsextract_cli/core/roh_regions.py:123` Later build declarations can silently replace conflicting earlier ones.
   - Trigger: Give ancestry roh an imprinted-regions BED with an hg19 track and interval followed by an hg38 track and interval for an hg38 sample.
   - Impact: Only the final declaration is checked, allowing hg19 coordinates to influence hg38 imprinted-region overlap results.
6. `src/wgsextract_cli/core/run_delta.py:119` Repeated evidence labels can hide conflicting builds.
   - Trigger: Use report diff on an hg38 report and a saved report with hg19 followed by hg38 overview build facts and no other contradictory labels.
   - Impact: The dictionary overwrites the first overview build and permits a positional comparison despite mixed-build evidence.
7. `src/wgsextract_cli/core/run_delta.py:488` A section with gene statuses but no findings skips gene interpretation comparison.
   - Trigger: Compare two saved report make manifests with matching ok ClinVar source statuses, empty findings and different statuses for the same gene.
   - Impact: The empty-findings shortcut runs before _genes and silently omits the changed gene interpretation.
8. `src/wgsextract_cli/core/sample_ploidy.py:169` Female-only ploidy rules are declared sex-independent.
   - Trigger: Call chrY for an unknown-sex BAM with a custom chrY 1 100 F 0 rule and a general * * * * 2 default.
   - Impact: The no-M shortcut bypasses sex detection and refusal even though the female rule differs from the default, permitting an unsupported ploidy choice.
9. `src/wgsextract_cli/core/sample_ploidy.py:359` Detected female samples inherit the wrong default from some custom ploidy tables.
   - Trigger: Call chrY for a female BAM with a custom ploidy file introducing F 0 before M 1 on the same interval.
   - Impact: The female branch supplies no assignment, letting bcftools use the last distinct sex and potentially call a haploid allele instead of excluding the region.
10. `src/wgsextract_cli/core/step_hygiene.py:16` Output names with glob metacharacters are not matched literally during cleanup.
   - Trigger: Start workflow discovery for sample[1].vcf with a staged significant_snp-indel_sample1.vcf.gz output beside the intended bracketed output.
   - Impact: The unescaped glob matches and deletes another output's staged data while missing the literal bracketed partial.
11. `src/wgsextract_cli/core/tabix_sites.py:414` Invalid BGZF diagnostic includes the unredacted source URL
   - Trigger: During remote ACMG site retrieval, let a public source redirect HEAD to a signed URL and return a damaged BGZF block at an indexed offset.
   - Impact: ByteSource retains the final response URL and _Blocks.at interpolates its private query into the error instead of redacting it.
12. `src/wgsextract_cli/core/variant_confidence.py:423` Per-ALT findings copy unsliced ClinVar significance
   - Trigger: Run workflow discovery on a multiallelic record retaining Number=A CLNSIG=Benign,Pathogenic, ALT=C,G and GT=0/1 through an annotation chain without ClinVar splitting.
   - Impact: The record-level filter passes and clinical_count treats the carried C finding as pathogenic because it includes G's significance.
13. `src/wgsextract_cli/core/variant_scores.py:211` Non-finite score input blocks valid fallback annotations
   - Trigger: Export a VCF allele carrying INFO/GERP=NaN and a matching FV_GERP score of 3.1.
   - Impact: float accepts NaN and the None-only fallback skips the valid score, leaving a non-finite conservation value in the exported result.
14. `src/wgsextract_cli/core/wes_regions.py:213` Display rounding changes the WES classification at the thresholds.
   - Trigger: Inspect an uncached indexed short-read alignment at 1x genome-wide depth with 9.999x measured over the exome targets.
   - Impact: Rounding to 10 before applying the depth threshold incorrectly labels the alignment WES instead of WGS.
15. `src/wgsextract_cli/core/ybrowse.py:254` A changed user-supplied snapshot can be recorded under the wrong source identity.
   - Trigger: Replace a local --snapshot A with B during compress_resource, before prepare_snapshot reopens the path for hashing.
   - Impact: The installer publishes A under B's digest, and a later install of B can keep A because publish validates only the installed resource.