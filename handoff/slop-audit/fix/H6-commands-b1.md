(AI): 11 high-severity bugs in ancestry, call and extract commands, found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `src/wgsextract_cli/commands/_help_catalog/lookup.py:10` Copy-pasting the allele-specific lookup example redirects stdout instead of passing the allele.
   - Trigger: Paste the unquoted T>C lookup example into a POSIX shell in a directory with an existing writable file named C.
   - Impact: Shell redirection truncates C and passes a locus missing its ALT.
2. `src/wgsextract_cli/commands/ancestry/_cfasta.py:211` Painting cache ignores which gVCF sample was selected
   - Trigger: Paint sample A then sample B from the same multisample gVCF into the same folder with the same reference.
   - Impact: The file and provenance checks omit the sample, allowing B's painting to use A's consensus before sample selection runs.
3. `src/wgsextract_cli/commands/ancestry/_relate_vcf.py:230` A present incompatible allele record can become a fabricated hom-ref call
   - Trigger: Run ancestry relate with a variants-only VCF passing the WGS fill gates and an A>C homozygote at a panel A>G site.
   - Impact: The incompatible record leaves the site absent from calls, so the output reports a fabricated A/A genotype and reference depth.
4. `src/wgsextract_cli/commands/ancestry/roh.py:545` A no-marker failure publishes a header-only marker output
   - Trigger: Rerun ancestry roh over an existing report with no shared markers and successful header-only bcftools output.
   - Impact: The marker gzip replaces the previous table before run_roh raises roh_no_markers.
5. `src/wgsextract_cli/commands/call/clair3.py:367` An ambiguous multi-reference CRAM index can be treated as proof there are no reads.
   - Trigger: Request Clair3 gVCF evidence for a CRAM whose supplied CRAI lists only -2 slices when Clair3 returns a merged VCF but no gVCF.
   - Impact: The index parser drops the ambiguous IDs and the caller publishes header-only evidence as though the requested contigs had no reads.
6. `src/wgsextract_cli/commands/call/extract.py:102` Mitochondrial calls write and delete a predictable temporary BAM alongside user files.
   - Trigger: Call mitochondrial variants for sample.bam in a folder already containing an unrelated sample_MT_temp.bam.
   - Impact: The temporary extraction overwrites the existing BAM and cleanup removes it and its index.
7. `src/wgsextract_cli/commands/call/phasing.py:505` Rephasing can overwrite the input VCF without warning.
   - Trigger: Run call phase on out/phased.vcf.gz with out as the destination and select one region of a larger VCF.
   - Impact: The scratch copy allows phasing to succeed and publication replaces the original VCF with only the selected region.
8. `src/wgsextract_cli/commands/consensus/cfasta.py:709` Female-sample check parses a complete header as a single evidence line.
   - Trigger: Generate whole-genome cFASTA from a VCF with a normal fileformat line followed by reference evidence declaring female sex and a reference containing chrY.
   - Impact: The line parser rejects the full header, so the sequence includes chrY despite the recorded sex.
9. `src/wgsextract_cli/commands/dev/benchmark/runner.py:150` Two runs started in the same second share one directory.
   - Trigger: Launch two benchmarks under the same output root in one second and cancel one after both start writing steps.
   - Impact: Both reuse the timestamp directory and cancellation removes the other run's logs and results.
10. `src/wgsextract_cli/commands/dev/fake_data.py:393` Streaming BAM generation can delete an existing fake.sam it never created.
   - Trigger: Generate a streaming fake BAM in a directory containing a pre-existing fake.sam.
   - Impact: The unconditional cleanup deletes that SAM although the streaming branch never created it.
11. `src/wgsextract_cli/commands/inspect/render.py:383` Concurrent exact coverage runs share one staging file.
   - Trigger: Start two exact coverage runs for one uncached destination and let one rename the shared temporary file while the other still writes it.
   - Impact: The second writer can modify a published report and then fail to rename the vanished temporary path.