(AI): 12 high-severity bugs in core subpackages (part 1), found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `src/wgsextract_cli/core/alignment/metrics.py:195` A real one-base SAM sequence is treated as an absent sequence.
   - Trigger: Inspect a BAM with primary sequences A and AAA and valid matching CIGARs.
   - Impact: The one-base read is discarded as if absent, producing a mean of three rather than two bases and an incorrect primary length distribution.
2. `src/wgsextract_cli/core/alignment/read_counts.py:67` SAM consumers cannot distinguish a failed samtools process from successful EOF.
   - Trigger: Realign a BAM with 10000 initial paired records and unplaced single-end reads where a broken index makes samtools view of * fail but sequential decoding works.
   - Impact: The pairing guard treats the failed query as empty, allowing paired extraction to omit the unplaced single-end reads.
3. `src/wgsextract_cli/core/issue_report/__init__.py:300` The redactor passed to the default title is never used, so that title skips redaction.
   - Trigger: A report uses --run with a result manifest containing a sample path in command and no title override.
   - Impact: The generated title bypasses redaction and includes the path in the GitHub link.
4. `src/wgsextract_cli/core/issue_report/redaction.py:295` Package-path exception can retain arbitrary private path components
   - Trigger: Build an issue report with a quoted log path under an unrelated wgsextract_cli directory followed by a private project name unknown to the redactor.
   - Impact: The substring exception preserves the full suffix, exposing that project name in diagnostics.
5. `src/wgsextract_cli/core/lookup/cfasta_lookup.py:263` Consensus lookup uses alleles from a wrong-build reference if contig names match
   - Trigger: A consensus lookup uses an unqualified site and an indexed reference from a different build with a shared contig name and a different base.
   - Impact: Only the consensus build is checked, so the lookup can report a homozygous reference call as a variant.
6. `src/wgsextract_cli/core/lookup/genotypes.py:517` Fallback gVCF calls use the VCF's caller and mapping-quality metadata
   - Trigger: Look up an absent FreeBayes VCF site recovered from a compatible GATK gVCF with low QD.
   - Impact: The fallback document uses the primary header and can omit the caller-specific low_qd confidence reason even when the overall status remains weak.
7. `src/wgsextract_cli/core/microarray/aadr.py:329` Concurrent exports targeting one prefix share and delete each other's staging files.
   - Trigger: Two independent microarray exports use the same output directory, base name and AADR panel concurrently.
   - Impact: Shared temporary paths let one writer modify another's published inode or remove its remaining files, corrupting the set.
8. `src/wgsextract_cli/core/microarray/raw_liftover.py:200` Liftover corrupts literal double quotes in valid CSV fields.
   - Trigger: Lift a valid CSV marker with a doubled embedded quotation mark in its ID.
   - Impact: The writer surrounds the decoded ID with quotes without escaping its literal quote, corrupting the identifier on reread.
9. `src/wgsextract_cli/core/mygenomes/outputs.py:166` Recording metrics can relabel a lab original as generated.
   - Trigger: Inspect records metrics on an uncatalogued lab BAM inside an older non-created genome folder.
   - Impact: The saved generated origin overrides entry_files' lab inference, permitting remove --remove-outputs to delete the original.
10. `src/wgsextract_cli/core/mygenomes/plan.py:594` Removal deletes files in directories its safety checks skip.
   - Trigger: An otherwise empty genome folder contains an uncatalogued lab report under .archive.
   - Impact: Both walks skip the directory even with include_hidden, so ordinary library removal recursively deletes the report.
11. `src/wgsextract_cli/core/personal_report/acmg_calls.py:211` ACMG report exposes phase-set values on unphased calls.
   - Trigger: Generate an ACMG report for a carried pathogenic variant with GT:PS equal to 0/1:100.
   - Impact: The finding publishes a phase set for an unphased genotype even though the canonical variant row correctly omits it.
12. `src/wgsextract_cli/core/personal_report/genotyping.py:66` The gene summary counts an unresolved Cyrius call as resolved.
   - Trigger: Report a standalone CYP2D6 PASS call with a nonempty diplotype and unresolved Cyrius call status.
   - Impact: The finding says unresolved but the summary counts the gene as resolved because genotype_unresolved is not no_call.