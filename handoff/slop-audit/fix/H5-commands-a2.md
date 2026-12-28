(AI): 12 high-severity bugs in reads, health and VCF commands, found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `src/wgsextract_cli/commands/health/long_read_repeats.py:270` STRkit's explicit ploidy overrides omit accession-named sex contigs.
   - Trigger: Run health repeats with STRkit, male sex and one explicit X copy on matching GRCh38 accession-named reads and reference.
   - Impact: The FMR1 row maps to NC_000023.11 but the override only recognizes X or chrX, so STRkit uses diploid rather than haploid calling.
2. `src/wgsextract_cli/commands/health/pharmcat_evidence.py:535` Lowercase definition REF alleles bypass deduplication after synthesis.
   - Trigger: Run health PGx with a custom PharmCAT directory containing two lowercase REF a definitions at one absent site with matching A sequence and callable companion evidence.
   - Impact: The raw lowercase key misses the uppercase lookup, duplicating the synthetic evidence record and counting one reference site twice in made_reference.
3. `src/wgsextract_cli/commands/health/repeats.py:409` A custom repeat's arbitrary ID can trigger an unrelated disease classification.
   - Trigger: Supply a custom catalog with a chr1 repeat named HTT and well-supported alleles of 20 and 45 repeats.
   - Impact: The ID-only lookup applies Huntington disease thresholds to an unrelated locus and reports a pathogenic result.
4. `src/wgsextract_cli/commands/health/smn.py:225` A failed SMN publication can discard a prior successful report.
   - Trigger: Rerun SMN with valid staged reports on another volume and run out of space copying the second file.
   - Impact: Both prior reports were unlinked before moving the new pair, so the old results are lost and publication is incomplete.
5. `src/wgsextract_cli/commands/reads/_merge.py:395` The staged merge can pass read-group validation when samtools view fails.
   - Trigger: During reads merge, let a staged BAM data block become unreadable while the header, index and EOF remain intact.
   - Impact: Quickcheck passes and the probe ignores an early nonzero samtools exit, allowing the damaged alignment to replace the destination.
6. `src/wgsextract_cli/commands/reads/_yfull.py:87` A supported mixed reference can be exported as CHM13 v2.0 without realignment.
   - Trigger: Use reads extract with --t2t on a CHM13v11Y alignment containing chrY reads.
   - Impact: The chr1-only shortcut exports GRCh38 Y coordinates under a CHM13v2.0 filename without realignment.
7. `src/wgsextract_cli/commands/reads/fastq_sets.py:73` Merging an unterminated FASTQ tail joins two records on one line.
   - Trigger: Merge two single-end lanes without interleaving when the first ends with a complete quality line but no final newline.
   - Impact: The raw copy joins the second header to the preceding quality string and publishes a corrupt FASTQ with an incorrect read count.
8. `src/wgsextract_cli/commands/reads/fastq_sets.py:310` The unknown-run sentinel can silently combine two kinds of reads.
   - Trigger: Split by run only with flowcells unknown and OTHER plus an unrecognized read header.
   - Impact: The literal unknown flowcell and unassigned read share a writer, and the output mixes origins despite the generic missing-origin warning.
9. `src/wgsextract_cli/commands/vcf/filter_trio.py:385` A failed rerun can destroy an existing trio result or leave it unindexed.
   - Trigger: Rerun vcf trio over an existing output and let the disk fill after bcftools opens the final destination.
   - Impact: The previous index is already removed and the old complete VCF is truncated, leaving no usable prior pair.
10. `src/wgsextract_cli/commands/vcf/index_files.py:162` Index publication does not verify its source VCF is unchanged.
   - Trigger: Replace the source BGZF VCF while vcf index is constructing offsets from the original open file.
   - Impact: The new index is published beside unrelated data, allowing indexed queries to miss records or read wrong offsets.
11. `src/wgsextract_cli/commands/vcf/merge.py:150` Contig spelling conflicts go undetected when a standard name has no length.
   - Trigger: Merge same-sample indexed VCFs declaring chr1 with a length and 1 without a length.
   - Impact: The lengthless spelling escapes the length comparison and the accession-only fallback, so concat represents one chromosome as two.
12. `src/wgsextract_cli/commands/vcf/repair.py:583` Delly repair can publish a file without the promised index.
   - Trigger: Rerun Delly repair over an existing indexed result using unsorted calls that reheader accepts but tabix rejects.
   - Impact: The prior VCF is replaced before indexing fails, and an explicit .vcf destination can even skip indexing altogether.