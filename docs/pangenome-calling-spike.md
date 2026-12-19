# Research spike: pangenome-aware DeepVariant calling

Status: **Research spike** (no runtime changes yet; benchmark on consumer
hardware before deciding whether to ship an opt-in path).

## Background

DeepVariant's pangenome-aware mode (`pangenome_aware_deepvariant`) conditions
its pileup images on haplotype paths from a human pangenome reference (such as
the HPRC Minigraph-Cactus graph) while reading ordinary linear-reference
alignments (for example BWA-MEM or BWA-MEM2 BAM/CRAM files on GRCh38).
Published DeepVariant evaluations report roughly **10% fewer small-variant
errors** on BWA-mapped short reads without requiring users to realign their
reads to a pangenome graph.

## Why it fits WGS Extract

- Most WGS Extract users already hold GRCh38 BAM or CRAM files aligned with
  BWA-MEM or BWA-MEM2; skipping realignment avoids hours of compute and
  hundreds of gigabytes of temporary space.
- `call small --caller deepvariant` already manages Docker and native
  `wgse-deepvariant` runs, stage journals (`stage_reads`, `make_examples`,
  `call_variants`, `postprocess_variants`), and explicit offline reference
  downloads (`ref` commands + `--download`).

## Unknowns to measure before implementation

1. **Consumer RAM and disk footprint:**
   - Measure `make_examples` peak RSS and wall time with the HPRC pangenome
     `.gbz` / haplotype index on 16 GiB and 32 GiB consumer hosts (Linux x86-64
     and Apple Silicon) at 4–8 threads on GIAB HG002 chr20, then whole-genome.
   - Record the compressed download size and unpacked library size of the
     pangenome reference asset and its pinned SHA-256 provenance/licence.
2. **Container vs native backend support:**
   - Upstream distributes pangenome-aware DeepVariant as a separate container
     image (`google/deepvariant:pangenome_aware_deepvariant-*`) with its own
     model checkpoint; check whether the native `wgse-deepvariant` C++ port
     can load its model without upstream-only graph dependencies.
3. **Reference and sex-chromosome compatibility:**
   - Confirm exact GRCh38 contig-naming requirements (`chr1` vs `1`) and
     validate on GIAB HG002 v4.2.1, GIAB X/Y, and T2T-HG002 Q100
     ([qualification benchmarks](hardware.md#qualification-benchmarks)).

## Proposed integration touchpoints (when qualified)

- **Reference asset:** an explicit opt-in `wgsextract ref pangenome` installer
  (SHA-256-pinned, offline by default) storing the `.gbz` / index under the
  reference library.
- **CLI option:** an opt-in flag on `call small --caller deepvariant` (e.g.
  `--pangenome`) that refuses to run unless the matching pangenome asset and
  compatible image/weights are already installed locally.
- **Resource estimates:** add measured RAM/disk rows to
  `core/_resource_calling.py` and `docs/resource_estimates.md` before enabling
  whole-genome runs.
