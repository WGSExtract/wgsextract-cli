(AI): 14 high-severity bugs in core modules (part 1), found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `src/wgsextract_cli/core/_acmg_data_tools.py:121` A resumed gnomAD response is not checked for its starting offset.
   - Trigger: During a gnomAD build without a published MD5, a retry receives a 206 for an earlier range of the same remaining byte count, such as a repeated record-aligned BGZF block.
   - Impact: The reducer can accept decodable duplicated records in place of omitted ones because the total alone passes and the returned range is never checked.
2. `src/wgsextract_cli/core/_ystr_ftdna_csv.py:548` Recognized additional family copies are silently lost without an expected copy.
   - Trigger: Import an FTDNA CSV with columns DYS393,DYS385c and values 13,15 but no DYS385 family cell or expected copies.
   - Impact: The parser recognizes the extra allele but silently returns only DYS393 without a mismatch or unknown-column warning.
3. `src/wgsextract_cli/core/acmg_manifest.py:17` A wrong-shaped ACMG manifest is treated as an absent manifest and can be overwritten.
   - Trigger: Run data get acmg-data with a non-object JSON manifest and let the first rebuild step complete.
   - Impact: The loader returns an empty mapping and the build saves a fresh manifest over the prior contents without reporting the malformed document.
4. `src/wgsextract_cli/core/atomic_output.py:154` A failed index publish can leave the old primary replaced on volumes without hard links.
   - Trigger: Staged alignment replaces an existing BAM on a filesystem with file IDs but no hard links, then index publication fails.
   - Impact: Only an identity marker exists, so rollback keeps the replacement and deletes the old index backup, losing the prior pair.
5. `src/wgsextract_cli/core/atomic_output.py:621` New CSI and TBI companions miss the source-mode inheritance used for other indexes.
   - Trigger: On POSIX, publish an annotation chain over a 0600 VCF with no existing index and a newly generated 0644 TBI in a shared directory.
   - Impact: The generic publisher preserves the VCF mode but skips TBI and CSI inheritance, exposing indexed genomic position metadata to other users.
6. `src/wgsextract_cli/core/calling_reference.py:135` Exact chrY-length evidence is skipped when checking a known alignment assembly.
   - Trigger: Run VEP with explicit GRCh37 on a chrY-only GRCh38 alignment and matching chrY-only FASTA without a recognized signature or assembly tag.
   - Impact: The exact chrY model is ignored and the forced assembly is then applied to GRCh38 coordinates, allowing wrong annotation.
7. `src/wgsextract_cli/core/clinical_evidence.py:105` MNV component subtraction can mix phased calls from different phase sets.
   - Trigger: Generate a personal report with a pathogenic 1|0 MNV listing an SNV in PS 10 and a pathogenic 1|0 call for the same SNV and gene in PS 20.
   - Impact: The allele-and-gene lookup compares haplotype indices across unrelated phase sets and drops a potentially independent pathogenic call.
8. `src/wgsextract_cli/core/config.py:916` Issue-report path redaction omits the private working-copy cache path.
   - Trigger: Build an issue report whose log mentions only a distinctive basename from [storage].working_copy_dir.
   - Impact: The redactor gathers top-level and dev paths but not storage paths, so that private name survives in shareable diagnostics.
9. `src/wgsextract_cli/core/data_catalog.py:801` Fetch failures expose unredacted custom catalog URLs
   - Trigger: Opt into catalog refresh with a signed HTTPS --url and let the request time out.
   - Impact: The warning prints the entire query and exception text may repeat it in the returned error.
10. `src/wgsextract_cli/core/dev_download_cache.py:156` Reading the umask briefly changes permissions for all process threads
   - Trigger: During the first cached download publication under umask 077, another thread creates a regular file while process_umask sets 022.
   - Impact: The process-wide mask can give the other file group and world read permission.
11. `src/wgsextract_cli/core/exon_callability.py:209` Reversed limitation coordinates corrupt base accounting.
   - Trigger: Supply health callability --exons with a callable CDS spanning 10–30 and limitation dup:20-15.
   - Impact: Only the exon and CDS bounds are checked, so the negative limited-base count incorrectly forces specialist_required.
12. `src/wgsextract_cli/core/exon_callability.py:422` The right flank can extend beyond the end of a contig.
   - Trigger: Use matching custom model and evidence contigs of length 100, a CDS ending at 100 and flank 2.
   - Impact: The result counts two nonexistent bases as unassessed and reports partial coverage of a fully callable interval.
13. `src/wgsextract_cli/core/gene_lists.py:284` Case variants can produce separate records for the same symbol.
   - Trigger: Use a custom report TSV with BRCA1 and brca1 on different intervals and perform a named lookup.
   - Impact: Case-sensitive merging followed by uppercase dictionary lookup discards the first interval and its metadata, potentially omitting a report match.
14. `src/wgsextract_cli/core/gene_summary.py:467` Rounded coverage can mark an incompletely callable exon as complete.
   - Trigger: Run lookup gene on a 25,000-base exon with one position below the depth threshold.
   - Impact: Rounding 0.99996 to 1 before classification removes that incompletely covered exon from exons_below.