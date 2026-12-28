(AI): 12 high-severity bugs in annotate, lineage and VCF commands, found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `src/wgsextract_cli/commands/_lineage/cfasta_yprivate.py:50` A same-length but different chrY reference silently changes reported private SNVs.
   - Trigger: Run lineage y-private on a cFASTA declaring a chrY M5 with an unmanaged same-length reference differing at an unlisted callable site.
   - Impact: The length and managed-file checks do not compare M5, so the original reference base can be reported as a private SNV.
2. `src/wgsextract_cli/commands/_lineage/chm13.py:36` A partially missing genotype is remapped as a confident call.
   - Trigger: Run lineage mt on a CHM13 all-sites VCF with a reference-only call elsewhere and GT 0/. at 9631 C>T.
   - Impact: Dropping the missing allele creates a definite reference call and emits rCRS 10208 T>C without a complete genotype.
3. `src/wgsextract_cli/commands/_lineage/chm13.py:152` A no-call record incorrectly satisfies the reference-evidence gate.
   - Trigger: Run lineage mt on a CHM13 variant-only VCF missing 9631 with one extra <NON_REF> row carrying GT ./..
   - Impact: The ALT-only gate admits it as reference evidence and the mapped variants can omit 10208C for a CHM13-matching sample.
4. `src/wgsextract_cli/commands/_lineage/yprivate.py:438` VCF filtering can keep a split allele that did not pass the candidate gates.
   - Trigger: Run lineage y-private --min-af 0.7 --min-alt-reads 5 with overlapping high-quality unknown A>C,G (GT 1/2, AD 5,20,1) and A>G (GT 1/1, AD 5,20) at a masked site.
   - Impact: The second row admits G globally by position and ALT, so the VCF also contains the first row’s failed one-read G, unlike the TSV.
5. `src/wgsextract_cli/commands/_lineage/yprivate.py:449` A failed recompression or index step can destroy the previous candidate VCF.
   - Trigger: Rerun lineage y-private over an existing indexed result and have bgzip fail after the destination is opened.
   - Impact: The previous candidate VCF is truncated and both possible index paths have already been removed.
6. `src/wgsextract_cli/commands/annotate/annotation_helpers.py:132` A fixed partial filename lets concurrent filters interfere.
   - Trigger: Start two annotation filters with the same destination and let the second open the shared partial before the first publishes.
   - Impact: The second writer can truncate the first result or remove its staging path during cleanup.
7. `src/wgsextract_cli/commands/annotate/chain_publish.py:97` Publishing a replacement chain VCF can leave an obsolete short-name index beside it.
   - Trigger: Publish a GTEx-only chain over chain_annotated.vcf.gz with an existing chain_annotated.vcf.csi.
   - Impact: Publication retires only appended index names, leaving a discoverable alternate CSI with offsets for the old VCF.
8. `src/wgsextract_cli/commands/annotate/custom.py:110` Custom annotation writes directly to a name that can be an input.
   - Trigger: Run custom annotation on an indexed annotated.vcf.gz with its parent as the output folder.
   - Impact: The prepared input and bcftools output are the same live path, so writing the output can destroy the source VCF.
9. `src/wgsextract_cli/commands/annotate/resource_cache.py:28` Replacing an input with the same length and mtime can reuse the old normalized resource.
   - Trigger: Replace a cached annotation source with a different same-size file at the same path, preserving its modification time and other normalization inputs.
   - Impact: The cache key collides and the ready check verifies only cached outputs, so subsequent matching uses obsolete annotations.
10. `src/wgsextract_cli/commands/health/common.py:223` An empty typing result deletes any existing file at its default outside-call path.
   - Trigger: Place a manually curated s.hla.pharmcat.tsv in the output directory and run HLA typing for s.bam with no confident HLA-A or HLA-B calls.
   - Impact: Empty-call cleanup unlinks the curated file without establishing that it is an unchanged output of a previous run.
11. `src/wgsextract_cli/commands/health/cyp2d6.py:260` A failed Cyrius run can replace one half of a previous report pair.
   - Trigger: Rerun CYP2D6 over a valid report pair when Cyrius exits zero with only a new TSV.
   - Impact: The previous TSV is replaced before the missing JSON is detected, leaving mismatched reports after failure.
12. `src/wgsextract_cli/commands/health/hla.py:207` A T1K run can pass and reuse stale genotype or allele outputs.
   - Trigger: Reuse a folder for another same-stem alignment when T1K exits successfully but omits the genotype file.
   - Impact: The destination check accepts the old genotype and can publish the preceding sample's HLA calls for PharmCAT.