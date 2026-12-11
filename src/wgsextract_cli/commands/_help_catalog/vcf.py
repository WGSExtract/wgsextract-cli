"""Help entries for ``vcf``."""

from . import _VCF_IN, CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "vcf clair3-onnx": _h(
        "Float32 Clair3 probabilities in NPY format at --output; no VCF.",
        "wgsextract vcf clair3-onnx --stage pileup --model pileup.onnx "
        "--tensors pileup.npy --output pileup.prediction",
    ),
    "vcf snp": _h(
        "snps.vcf.gz (+ .tbi); with --reference-evidence gvcf also "
        "bcftools.g.vcf.gz (+ .tbi).",
        "wgsextract vcf snp --input sample.cram",
        "wgsextract vcf snp --input sample.cram --region chrM",
    ),
    "vcf indel": _h(
        "indels.vcf.gz (+ .tbi); with --reference-evidence gvcf also "
        "bcftools.g.vcf.gz (+ .tbi).",
        "wgsextract vcf indel --input sample.cram",
    ),
    "vcf freebayes": _h(
        "freebayes.vcf.gz (+ .tbi).",
        "wgsextract vcf freebayes --input sample.cram --region chr20",
    ),
    "vcf gatk": _h(
        "gatk.vcf.gz (+ .tbi).",
        "wgsextract vcf gatk --input sample.cram",
    ),
    "vcf deepvariant": _h(
        "deepvariant.vcf.gz (+ .tbi), deepvariant.vcf.gz.steps.json; optional "
        "deepvariant.g.vcf.gz (+ .tbi). Resume work: .deepvariant.work.",
        "wgsextract vcf deepvariant --input sample.cram",
        "wgsextract vcf deepvariant --input hifi.bam --pacbio",
        "wgsextract vcf deepvariant --input sample.cram --force-step call_variants",
    ),
    "vcf clair3": _h(
        "clair3.vcf.gz (+ .tbi).",
        "wgsextract vcf clair3 --input ont.bam",
    ),
    # vcf: annotation, filtering and analysis
    "vcf filter": _h(
        "filtered.vcf.gz (+ .tbi).",
        f"wgsextract vcf filter {_VCF_IN} --genes BRCA1,BRCA2 --bed targets.bed",
        f"wgsextract vcf filter {_VCF_IN} --expr 'QUAL>30'",
    ),
    "vcf export": _h(
        "<input stem>_variants.tsv (or .parquet with --format parquet) and "
        "<input stem>_variants.sqlite: one row per variant allele, with its "
        "annotations.",
        f"wgsextract vcf export {_VCF_IN} --bed targets.bed",
        f"wgsextract vcf export {_VCF_IN} --preset acmg-sf --region chr17",
        "wgsextract vcf export --vcf-input clinvar_annotated.vcf.gz --format parquet",
    ),
    "vcf compare": _h(
        "compare.summary.json and compare.summary.tsv (or .parquet); "
        "optional per-allele table, indexed anchor VCF, and indexed two-callset VCF partitions.",
        "wgsextract vcf compare --callset a=caller-a.vcf.gz --callset b=caller-b.vcf.gz --ref GRCh38.fa",
        "wgsextract vcf compare --callset a=caller-a.vcf.gz --callset b=caller-b.vcf.gz --ref GRCh38.fa --atomize --emit-partition-vcfs --outdir comparison",
        "wgsextract vcf compare --mode unique --callset child=child.vcf.gz --callset parent=parent.g.vcf.gz --include child --exclude parent --reference-evidence gvcf --emit-vcf",
    ),
    "vcf info": _h(
        "Prints a VCF summary (reference model/build, samples, format, record counts); "
        "writes no files unless --card is set.",
        f"wgsextract vcf info {_VCF_IN}",
    ),
    "vcf index": _h(
        "<input>.tbi (or .csi for a BCF or contigs over 512 Mb) beside the VCF.",
        f"wgsextract vcf index {_VCF_IN}",
    ),
    "vcf unindex": _h(
        "Deletes the VCF's .tbi and .csi index files; writes nothing.",
        f"wgsextract vcf unindex {_VCF_IN}",
    ),
    "vcf compress": _h(
        "BGZF VCF and .tbi. Uses <stem>_bgzf.vcf.gz if the default name would "
        "match the input.",
        f"wgsextract vcf compress {_VCF_IN}",
    ),
    "vcf sort": _h(
        "<stem>_sorted.vcf.gz (+ .tbi, or .csi for contigs over 512 Mb).",
        f"wgsextract vcf sort {_VCF_IN}",
    ),
    "vcf gvcf-to-vcf": _h(
        "<stem>.vcf.gz (sample.g.vcf.gz gives sample.vcf.gz) + .tbi: the "
        "gVCF's variant calls only. Drops reference blocks and no-calls and "
        "trims symbolic <NON_REF> and <*> alleles.",
        "wgsextract vcf gvcf-to-vcf --vcf-input sample.g.vcf.gz",
    ),
    "vcf merge": _h(
        "<stem>_merged.vcf.gz + .tbi: every record of the VCFs, sorted by position.",
        "wgsextract vcf merge --vcf-input snps.vcf.gz --extra-vcf sv.vcf.gz",
    ),
    "vcf variantqc": _h(
        "<stem>.variantqc.html interactive VariantQC report from DISCVRSeq.",
        f"wgsextract vcf variantqc {_VCF_IN}",
    ),
    "vcf granite-qc": _h(
        "<stem>.granite_qc.json quality metrics report from granite qcVCF.",
        f"wgsextract vcf granite-qc {_VCF_IN}",
    ),
    "vcf trio": _h(
        "trio_<mode>.vcf.gz, trio.manifest.json. VCF denovo/comphet: "
        "trio_<mode>_inconclusive.vcf.gz. BAM/CRAM: trio_joint.vcf.gz "
        "and trio_denovo_isolated.vcf.gz (denovo).",
        "wgsextract vcf trio --proband child.vcf.gz --mother mother.vcf.gz "
        "--father father.vcf.gz --mode denovo",
    ),
    "vcf repair": _h(
        "<input stem>_prepared.vcf.gz (+ .tbi or .csi); with --source ftdna, "
        "<input stem>_repaired.vcf.",
        f"wgsextract vcf repair {_VCF_IN}",
        f"wgsextract vcf repair {_VCF_IN} --ref hs38.fa --normalize",
        "wgsextract vcf repair --source ftdna --input ftdna.vcf",
    ),
}
