# Troubleshoot a WGS Extract run

Start with the message next to the code: it names the file, option or
resource involved. The CLI prints a guide URL for documented messages. In
the app, the **Troubleshooting guide** link opens the section in your
browser. Neither displaying the message nor opening the result card loads
the page. The link contains no sample name, file path or other run data.
In the New UI, a job or preflight check puts the cause and any recovery
action first. **Technical details** shows the original diagnostic when it
adds information. A recovery action that needs a download asks for approval
again; it does not reuse the failed run’s permissions.

## Options and tools

### `usage`

The command couldn't run with those options. Check the first line of the
error for the missing or incompatible option. Run `wgsextract help <command>`
for required inputs and examples. In the app, check the selected input
format and any extra options under [Advanced mode](../gui/docs/modes.md).

### `missing_dependency`

Exit code 3 means WGS Extract identified a missing prerequisite, such as
an external program, a matching reference genome (`reference_missing`), or
public data (`public_data_missing`). This includes missing data for
`annotate clinvar`, `annotate revel`, `annotate cadd`, `annotate gerp`,
`annotate phylop`, `annotate gnomad`, `annotate spliceai`,
`annotate alphamissense` and `annotate pharmgkb`, missing gnomAD SV tables
during `annotate gnomad-sv` or `data check gnomad-sv`, and a missing cache
for either VEP engine (`vep_cache_missing`) during `data check vep`.
Some missing data still cause exit 1, including missing tracks during
`annotate regulatory` or `annotate gtex`. An unreadable or damaged VEP cache,
an incomplete gnomAD SV install (including saved download parts or a partial
table) during `data check gnomad-sv` or `annotate gnomad-sv`, or an installed
gnomAD SV table that changed or became unreadable since install during
`annotate gnomad-sv`, also causes exit 1.
Follow the installation instructions in the error or run
`wgsextract tools needs --check -- ...` to check the command’s requirements. In the app, open
[Tools](../gui/docs/tools.md) for programs or
[Reference Data](../gui/docs/reference-data.md) for references and public data.

### `output_not_writable`

WGS Extract couldn't write results to the destination folder (for example,
`WGSEv6/` beside read-only lab originals). Pass `--outdir` on the CLI or
choose a writable output folder in Settings or the run form. See the
[output location rules](standards/output-locations.md).

## Check the input, index and reference

### `index_missing`

WGS Extract needs an index to read part of this file. Create the index using
the command named in the error. Keep it beside the original file.

### `index_stale`

The index is older than the data it describes and couldn't be verified.
Rebuild it from the current file, especially if that file was edited or
replaced.

### `index_mismatch`

The index doesn't describe this file. If you copied data and index
separately, verify they belong together. Rebuild the index from the exact
file you selected instead of renaming another file's index.

### `assembly_mismatch`

Two inputs use different genome builds. Select files from one build, such
as GRCh38. Renaming chromosomes does not convert positions between builds.

### `reference_mismatch`

The reference doesn't match the input's sequences. Select the FASTA used
to align the reads or call the variants, including the same contigs.
See [calling reference](calling-reference.md).

### `reference_missing`

The command could not find a local reference FASTA (exit code 3). When the
input header identifies a catalogued genome, the error prints its exact
`wgsextract ref get <CODE>` install command. Otherwise list available
references with `wgsextract ref list`, install the matching one, or pass its
FASTA with `--ref`.

### `public_data_missing`

An analysis needs public support data that is not installed. The message names
the missing resource. Install it locally or review the operation's download
option before trying again. In an analysis batch, jobs still queued for that
batch are cancelled with the same code and reason.

### `sample_mismatch`

The VCF was called from a different sample's reads. Select the VCF made
from this BAM or CRAM, or select the corresponding alignment.

### `no_y_chromosome`

The sample is declared female or has enough sex-chromosome evidence for a
female call. Use mtDNA for maternal lineage. If you have evidence of a Y
chromosome, `--force` allows an exceptional run without changing the saved
sample fact. Use `wgsextract library facts set --input FILE --sex VALUE` to correct a
sample declaration.

### `vep_cache_missing`

VEP can't find a complete local annotation cache for the selected engine,
species, build and release. Correct the cache path if it is already
installed. Otherwise use the `data get vep` command named in the error or
install the matching cache in [Reference Data](../gui/docs/reference-data.md).
See [VEP engines and caches](vep-engines.md).

## Conversion verification

### `conversion_changed`

A file in the conversion or verification record was changed, moved or could
no longer be read. The record cannot authorize source removal. Keep the
original and run a new conversion before trying again.

### `conversion_mismatch`

The server could not show that the converted file preserves the original
alignment. Keep the original and inspect the verification job's log.

### `source_removal_failed`

The server could not safely move the source. If the job reports a recovery
path, the moved file is still there; check that path before retrying.

## FASTQ archives

See [FASTQ archives](fastq-archive.md) for supported formats and examples.
Keep the original reads until you've verified the archive.

### `fastq_input_missing`

Select an existing, readable local FASTQ or archive. If it's on a removable
or network drive, make sure the drive is mounted and the file is accessible.

### `fastq_invalid_input`

For paired-end reads, give two distinct files: mate 1 and mate 2. If you have
one single-end file, leave the second input unset.

### `fastq_invalid_output`

Restore writes plain, uncompressed FASTQ. Choose a filename ending in
`.fastq` instead of `.fastq.gz`.

### `fastq_output_conflict`

Choose a new output name or folder. The reads, archive, restored files and
result sidecars must not overwrite one another or existing files.

### `fastq_publication_failed`

An output could not be moved into place safely. Check the output folder's
permissions and free space, or try a writable local folder with unused names.

### `fastq_archive_failed`

Read the preceding tool error. Check that the input files are complete and
readable and that the output and temporary folders have free space.

### `fastq_restore_failed`

Check that the archive finished writing or transferring and that its codec
is available. Check the destination's space and permissions before retrying.

## Runs of homozygosity

[`ancestry roh`](roh.md) looks for stretches where the two copies of a chromosome
match. It needs a sample VCF and local population frequencies on the same
reference build.

### `roh_input_unreadable`

Check that the sample VCF or BCF is readable and the transfer completed.
For a provider VCF, see [preparing a VCF](variants.md#preparing-a-vcf-from-a-provider).

### `roh_gvcf`

Use the caller's ordinary variants VCF instead of its gVCF. Reference blocks
in a gVCF aren't markers that `ancestry roh` can use.

### `roh_no_gq`

The VCF has no genotype-quality field. Prefer a caller's output with `GQ`.
If you intend to use these calls without quality filtering, set `--min-gq 0`
and interpret the result accordingly.

### `roh_no_markers`

No usable sample calls match the frequency file in the chosen region. Check
the build, chromosome coverage, and genotype-quality filter. A frequency
file for just one chromosome cannot cover another chromosome.

### `roh_af_missing`

Supply a local population-frequency file with `--af-file`. Choose a sites
VCF/BCF or a prepared frequency table from the sample's build; see
[supported inputs](roh.md#population-allele-frequencies).

### `roh_af_build_mismatch`

Use frequencies on the sample's build. If the mismatch is between the
frequency file header and `--af-build`, verify the file's source and correct
the option. Relabeling coordinates does not change their build.

### `roh_af_build_unknown`

The file doesn't identify its reference build. Verify the build from the
data provider, then pass it with `--af-build`.

### `roh_af_tag_missing`

Select a frequency field in the file's VCF header with `--af-tag`. The message
lists candidate fields. If there are none, use a different file.

### `roh_af_unreadable`

Check that the file is intact. A plain frequency table needs four
tab-separated columns: `CHROM`, `POS`, `REF,ALT` and `AF`. If the message
names `bgzip`, check available temporary space and try again.

### `roh_af_unsorted`

Sort the frequency records so each chromosome is contiguous and positions
are in ascending order. For VCF/BCF, use `bcftools sort`.

### `roh_af_index_failed`

Read the `tabix` error in the message. Check the temporary or reference
library folder for free space and write permissions, and verify that the
frequency file is complete and sorted.

### `roh_regions_missing`

Check that `--imprinted-regions` points to a readable local BED file.
Omit it if you intend to use the built-in intervals.

### `roh_regions_unreadable`

Fix the line named in the error. A BED interval needs a chromosome,
a zero-based start and an end greater than the start.

### `roh_regions_build_unknown`

Confirm the intervals' build with their source. Declare it at the top of
the BED file, for example `track name=imprinted db=hg38` for GRCh38.

### `roh_regions_build_mismatch`

Use intervals on the sample's build, or convert the coordinates using a
suitable liftover chain and verify the resulting intervals.

### `roh_variants_only`

The VCF lacks homozygous-reference calls, so the ends of runs may be less
precise. Use a VCF with explicit reference calls at the frequency sites
when boundaries matter. See [markers and model](roh.md#markers-and-model).

## Research panels

### `panel_invalid`

Fix the fields listed in the error, then run `wgsextract health panel check` before
auditing a sample. Check the [panel format and examples](panel.md) if a field
or rule is unfamiliar.

### `panel_research_only`

A panel checks hypotheses chosen by its author; it does not diagnose a
condition or establish that a gene has no relevant variants. Review the
[audit inputs and limits](panel.md#audit-a-sample).

## Recheck or compare runs

See [Recheck and delta](recheck-and-delta.md) for examples and file formats.

### `manifest_unreadable`

Select the `.manifest.json` written by the run, not the result card or the
variant file. Check permissions and confirm the JSON file is complete.

### `answers_unreadable`

Check that `--answers` points to an existing, readable JSON file. Use the
saved recheck answers, not the earlier run's manifest.

### `unsupported_schema`

The JSON does not have the format the operation expects. Select the proper
manifest or saved answers file. If it came from an incompatible release,
regenerate it with a compatible WGS Extract version rather than editing
the schema label.

### `delta_build_mismatch`

Compare runs made against the same reference build. The same chromosome
position on two builds can refer to different bases.

### `delta_command_mismatch`

Choose two manifests made by the same command. Different commands produce
different kinds of results, which a delta cannot compare.

### `delta_sample_mismatch`

Choose two runs of the same sample. Check the input and sample identity in
each manifest; don't rename one sample to force a comparison.

## Warnings about results

### `low_coverage`

Too few reads cover some of the positions under study. Use the region and
threshold in the message to see what was affected. Treat negative findings
in poorly covered regions as uncertain. See [Genotype QC](genotype-qc.md).

### `no_variants`

No calls met the command's criteria. Check the selected sample, region,
reference build and filters. An empty variants file does not show that
every base was [assessed as reference](reference-evidence.md).

### `no_call`

The tool couldn't make a reliable call. Check its reported evidence,
coverage and supported inputs. Don't count a no-call as a negative result.
See [Typing](advanced-analysis.md#typing).

### `no_variants_phased`

The phasing tool did not assign any variants to chromosome copies. Check
for heterozygous calls, matching sample names and reads that span more than
one informative site. See [Phasing](advanced-analysis.md#phasing).

### `imputed_vcf`

Some genotypes were inferred from a population panel rather than read
directly. Keep imputed calls labeled and confirm any important result with
independent evidence. See [Imputation](imputation.md).

### `annotation_ref_mismatch_excluded`

Some records were excluded because their reference alleles did not match
the reference sequence. Check the build and release of the resource in
the message; don't bypass the mismatch by changing a contig name alone.
