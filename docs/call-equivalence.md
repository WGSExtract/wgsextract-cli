# Comparing calls after alignment reordering

WGS Extract keeps bcftools' overlapping-pair quality correction enabled.
With bcftools 1.25 / HTSlib 1.25, changing the order of alignment records tied
at a coordinate can change indel QUAL and FORMAT/PL even when the decoded
alignment record multiset is identical. See #3173 (overlapping-pair order
sensitivity) and the public four-read fixture in
`tests/fixtures/bcftools_overlap_order/`.

Alignment multiset equality therefore does **not** promise identical call
confidence after a re-sort or shard merge. It also does not guarantee that
alleles or genotypes remain unchanged: a confidence change can cross a calling
or filtering threshold. Such changes must fail equivalence, not be excused by
this known effect.

## Comparison modes

Keep exact VCF-body comparisons when ordered alignments are unchanged,
including streamed versus materialized forms of the **same ordered merge**.
Changing only VCF storage, annotation implementation or parallel contig calling
is not permission to ignore confidence differences.

For a comparison that deliberately changes equal-coordinate alignment order,
use the explicit mode below after verifying the decoded record multiset,
reference, caller version, settings and normalization are unchanged:

```sh
bcftools view -Ov -o out/before.vcf before.vcf.gz
bcftools view -Ov -o out/after.vcf after.vcf.gz
python scripts/compare_reordered_calls.py out/before.vcf out/after.vcf \
  --reordered-alignments --report out/call-comparison.jsonl
```

The comparator streams identically normalized and ordered VCFs. It requires
exact alleles (CHROM/POS/REF/ALT), GT (including phase), INFO/DP, FORMAT/DP and
AD for every sample. Sample identity, record counts, FILTER, FORMAT keys
(including PL's presence and position) and every other body field except QUAL
and FORMAT/PL values also remain exact. It does not match
records by position alone, reorder ALTs, intersect call sets, or discard
missing/extra calls. Each input must contain exactly one `#CHROM` sample header
before its records; missing or duplicate headers raise an error, including for
empty or metadata-only inputs. The sample headers are compared. Metadata (`##`)
lines do not affect acceptance, but the summary's `metadata_differs` flag reports
whether they differ. Review differing reference, contig and caller metadata
before accepting the reordered-alignment mode's preconditions.

QUAL and PL are **reported separately**, not subjected to an invented numeric
tolerance. Every differing row is written to JSONL with both complete records,
both confidence values (including missing values), and its acceptance result.
The final summary counts differing, confidence-differing and rejected rows.
`compared_records` counts paired data records, excluding headers and unpaired
extra records. A valid pair of zero-call VCFs reports zero compared records.
Exit 0 in this mode means equality excluding those two confidence fields, not
byte identity or confidence equivalence. Review the report alongside any
threshold-dependent downstream outputs. There is no demonstrated universal
safe QUAL/PL tolerance. The four-read example differs by 12.0001 QUAL units.

Without `--reordered-alignments`, the comparator requires exact body rows,
including QUAL and PL. It never disables overlap correction. The `-x` arm of
the upstream reproduction is diagnostic only, not a product change.

## Equivalence-check audit for #3173

Reviewed tracked tests, `scripts/`, native benchmark/caller smoke tests,
packaging qualification checks and documented byte-identity results. Also
reviewed untracked evidence retained for
[#3052 (BWA-MEM3 qualification)](https://github.com/WGSExtract/wgsextract-cli/issues/3052):
its caller-parity scripts and current slice driver. These `scratch/3052/` paths
are not shipped files and are absent from a fresh checkout.
No existing tracked VCF-body gate was found that both changes equal-coordinate
alignment order and promises identical QUAL/PL. The targeted addition is an
opt-in comparator plus regression coverage, not a blanket weakening of gates.

| Check / location | Decision and reason |
| --- | --- |
| Untracked [#3052 evidence](https://github.com/WGSExtract/wgsextract-cli/issues/3052): `scratch/3052/minipc/slice.py`: `call_mode`, `qualify`, `verify_passed`; `scratch/3052/caller-parity/{test_stream_driver,stream,validate_evidence}.py` | Unchanged. The current driver feeds one `samtools merge -c -p -u` stream to mpileup, using the same shard list/order as the materialized merge. Exact full VCF-body hashes remain required. The earlier multi-input topology and the mate-swap experiments are diagnosis, not the current gate. |
| `tests/test_contig_calling.py` serial/parallel, thread-budget, high-depth and resume comparisons | Unchanged. Same ordered input alignment; contig partitioning does not reorder reads within a contig. |
| `tests/test_alignment_commands.py` CRAM profile calls; `tests/test_realign_streaming.py`, `test_realign_resources.py`, staged/chunked alignment tests | Unchanged. Ordered decoded alignment records are checked, or the checks compare alignments rather than making VCF confidence promises. |
| `scripts/bwa_mem3_qualification.py` | Unchanged. Compares ordered mapper records, reuses outputs only for identical ordered record hashes, and measures truth-set accuracy. Not a reordered-call QUAL/PL equality gate. |
| `scripts/giab_qualification.py`, `scripts/qualify_30x.ps1` | Unchanged. Truth-set metrics/qualification orchestration, not confidence equality after tie reordering. |
| `tests/test_vcf_call.py`, `test_caller_gvcf.py`, `test_vcf_pipeline_helpers.py` | Unchanged. Same alignments or VCF transformation/serialization checks. VCF concatenation is not alignment shard merging before mpileup. |
| `scripts/benchmark_microarray_parallel.py`, `tests/test_microarray_merge.py` | Unchanged. Export equality, no reordered alignment pileup. |
| `native/pairhmm/tests/haplotypecaller*.sh`; `native/deepvariant/tests/{smoke.sh,postprocess_merge.py,postprocess_memory.py}` | Unchanged. Same ordered caller input or postprocessing of already-computed predictions; not this bcftools overlap mechanism. |
| `native/bench/bench.sh`, mapper upstream tests, `packaging/windows-arm64/tests/{pipeline_smoke,minimap2_smoke,bwa_smoke}.py` | Unchanged. Ordered alignment hashes or same-input tool qualification; a captured VCF hash alone is not a promise for arbitrary re-sorts. |
| `docs/pipeline-equivalence-2837.md`, platform and native qualification reports | Historical measured exact matches remain valid for their stated inputs. They do not establish arbitrary tie-order invariance. |

New comparisons of genuinely reordered alignments can use the comparator above;
existing same-order gates must not switch to its opt-in mode just to pass.
