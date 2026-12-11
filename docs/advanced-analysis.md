# Choose an advanced analysis

Start with the file you have and the question you want answered. These
analyses do different jobs; you don't need to run all of them. In the
desktop app, switch to [Advanced mode](../gui/docs/modes.md) for additional
options. For a CLI command below, use `wgsextract help <command>` to check
the exact inputs and options before running it.

## Variant calling

**Question:** Where do the sequencing reads differ from the reference?

Start with a BAM or CRAM, its index and the exact reference used to align it.
Use `call small` and `call small --variants indel` for small variants with bcftools, or choose a
caller suited to your sequencing platform (for example `call small --caller deepvariant`
or `call small --caller clair3`). Use `call sv` for larger rearrangements. Start with a
small region if the caller supports one to verify the input, reference and
options before a whole-genome run.

A variants VCF lists differences. It usually can't tell you whether
unlisted bases were confidently reference or simply not assessed. If that
matters, read [reference evidence](reference-evidence.md) before choosing
your output. See [calling reference](calling-reference.md) and
[variant calling options](variants.md).

## Annotation

**Question:** What is known about variants already in my VCF?

Use `annotate vep` for effects on transcripts, `annotate clinvar` for matching
ClinVar records, or `annotate gnomad` for population frequencies. Each answers
a different question. Check that the VCF and annotation resource use
compatible builds, and record the resource's release. An annotation is
information about a variant, not confirmation that the call is correct
or that it affects your health.

See [VEP engines and caches](vep-engines.md) and
[annotation resources](variants.md#annotation-resources).

## Phasing

**Question:** Which variants are on the same copy of a chromosome?

Use `call phase` with a variants VCF and supporting reads. The sample and
reference must match. Phasing can connect variants that reads span; it
usually cannot establish who a chromosome copy came from without
additional evidence. A phase block connects only the variants in that
block. Don't compare the order of the two copies across unrelated blocks.

See [long-read workflows](ont.md) and
[`no_variants_phased`](error-codes.md#no_variants_phased).

## Imputation

**Question:** Can I estimate genotypes that were not directly measured?

`call impute` can infer genotypes at sites in a reference panel from a
GRCh38 low-coverage alignment or genotype-only VCF. It requires a local
panel that covers the chromosomes being analysed. If you have enough
sequence coverage, call the variants from the reads instead. Keep
imputed genotypes labeled and don't use them to confirm a rare finding.
See [inputs, setup and limits](imputation.md).

## Typing

**Question:** What allele, copy count or repeat length is supported at a particular locus?

Use the tool for the locus and data type: `health hla` for HLA, `health repeats`
for supported short tandem repeats, or `health pgx` for supported
pharmacogenes. These commands do not all take the same inputs or support
the same sequencing platforms. Check the tool's requirements and review
no-calls separately from calls. Do not make health or medication decisions
from an unconfirmed result.

See [pharmacogenomics and repeat typing](variants.md#pharmacogenomics-and-repeat-typing).

## Research panels

**Question:** How can I apply the same set of genes, sites or rules to my sample?

Use `health panel check --panel my_panel.toml` to validate the panel and resolve its
genes. Add `--json` to see the resolved gene spans. Use `health panel audit` to apply
the panel to a sample. Check the reference build, units and any required
annotations before interpreting a result. Use
[reference evidence](reference-evidence.md) if the distinction between a
reference call and no evidence matters. See the [panel guide](panel.md)
for a worked example and interpretation limits.

For adaptive sampling, `health panel bed` makes padded intervals from a gene list or
preset. It does not read research panel definitions.

## Glossary

| Term | What it means here |
| --- | --- |
| Reference build | The version of the reference sequence and its coordinate system, such as GRCh38. |
| BAM / CRAM | Sequencing reads aligned to a reference; CRAM may need the matching reference to decode. |
| VCF / gVCF | A table of variant calls. A gVCF can also describe evidence at sites without a variant call. |
| Genotype | The alleles called for one sample at a site. A no-call means the alleles couldn't be assigned. |
| Haplotype | Alleles carried together on one chromosome copy. Phasing tries to identify which copy carries each allele. |
| Allele frequency (AF) | How common an allele was in a studied population. It is not a probability that your call is correct. |
| Reference panel | A set of observed genotypes or haplotypes used as a model for other samples. |
| Research panel | A recipe defining the genes, sites and rules to inspect in a sample. It is not a reference population. |
