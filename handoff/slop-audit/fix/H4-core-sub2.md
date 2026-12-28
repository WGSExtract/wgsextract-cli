(AI): 12 high-severity bugs in core subpackages (part 2), found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `src/wgsextract_cli/core/personal_report/variant_sections.py:291` An unavailable SV frequency table is reported as zero carried variants.
   - Trigger: Delete the SV frequencies TSV after an annotation with rare carried variants and regenerate the report.
   - Impact: The empty fallback produces a false zero carried PASS count and no rare findings instead of indicating unavailable evidence.
2. `src/wgsextract_cli/core/raw/cfasta_evidence.py:246` Consensus FASTA extraction emits literal '=' for deletion-plus-insertion anchors.
   - Trigger: Extract an MT consensus from A=C with a homozygous T insertion anchored at position 2.
   - Impact: The biological sequence becomes A=TC rather than ATC because the deleted anchor is emitted literally.
3. `src/wgsextract_cli/core/raw/cfasta_evidence.py:279` A missing contig can publish an empty file before raising.
   - Trigger: Run consensus mt on a chr1-only cFASTA with an existing derived MT FASTA destination.
   - Impact: The atomic output context publishes an empty file before the no-contigs error, destroying the previous result.
4. `src/wgsextract_cli/core/raw/cfasta_info.py:585` Sex statistics may count PAR sequence even when final analysis recognizes the build.
   - Trigger: Detail-inspect an unindexed GRCh38 X then Y without build or length tags, with one PAR heterozygote, 1000 non-PAR X calls and an all-N Y.
   - Impact: The later Y length establishes the build too late to exclude the PAR call, yielding a false Female inference instead of unknown.
5. `src/wgsextract_cli/core/raw/cfasta_phase.py:72` Indexing a FASTA can change inferred sex and resulting phase mode.
   - Trigger: Phase a proband with X and an unrecognized 60000-base Y containing 50000 Ns then 10000 As, before and after indexing.
   - Impact: Only the streaming path counts the called Y tail, changing male inference and X inheritance mode.
6. `src/wgsextract_cli/core/raw/cfasta_phase.py:757` A failed paternal output still triggers publication of the maternal output.
   - Trigger: Let paternal bgzip fail on close during consensus phase while the maternal compressor succeeds.
   - Impact: The maternal finally block still publishes, replacing one member of a previous pair despite command failure.
7. `src/wgsextract_cli/core/raw/cfasta_targets.py:147` A deletion-plus-insertion anchor is missed by deletion lookahead.
   - Trigger: Generate chip targets for a reference-matching A immediately followed by a deletion with insertion anchor (=).
   - Impact: The lookahead misses the deleted position and reports a homozygous reference SNP instead of a spanning indel.
8. `src/wgsextract_cli/core/raw/gvcf_to_hfasta.py:579` A same-length reference can contradict the source contig's known checksum.
   - Trigger: Extract haploid MT with ALT policy at R using an explicit same-length G reference despite a source M5 for an A reference.
   - Impact: The selected allele flips from G to A while the emitted checksum still identifies the A reference.
9. `src/wgsextract_cli/core/raw/segment_match.py:389` Regional comparisons can report segments beyond the region actually compared.
   - Trigger: Compare matching chr1:9999-10002 on a 100 kb chromosome with no map and --min-cm 0.02.
   - Impact: Two touched bins inflate the four-base comparison into a 1–20000 shared segment that incorrectly passes the threshold.
10. `src/wgsextract_cli/core/ref_library/ncount.py:88` Publishing the two N-count sidecars can leave a mixed-generation result on failure.
   - Trigger: Recount Ns over an existing output pair while the nbin destination is locked against replacement but ncnt is writable.
   - Impact: The first replacement persists after the second fails, leaving inconsistent files and losing the old ncnt.
11. `src/wgsextract_cli/core/ref_library/ncount.py:110` A FASTA description containing '>' can become a fake sequence at a chunk boundary.
   - Trigger: Count Ns in a FASTA whose description contains a second > before a read boundary and whose newline follows that boundary.
   - Impact: Holding back only the final > splits one header into two and assigns following Ns to a fictitious contig.
12. `src/wgsextract_cli/core/ref_library/segmented.py:152` Last-Modified is treated as strong too early for an HTTP client.
   - Trigger: Resume an unpinned download behind a proxy whose Date clock is two seconds ahead of the file server when two equal-size revisions share a Last-Modified second and no ETag.
   - Impact: The one-second test accepts the timestamp without evidence of synchronized clocks, so matching If-Range replies can combine old and new bytes.