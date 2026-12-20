"""Help entries for ``call``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "call small": _h(
        "snps.vcf.gz by default, indels.vcf.gz with --variants indel, or a caller-specific VCF, all indexed.",
        "wgsextract call small --input sample.cram",
        "wgsextract call small --input sample.cram --variants indel",
        "wgsextract call small --caller deepvariant --input sample.cram",
    ),
    "call all": _h(
        "Each type's own VCF (snps.vcf.gz, indels.vcf.gz, the SV caller's VCF, "
        "cnv.vcf.gz), with --reference-evidence gvcf one bcftools.g.vcf.gz for "
        "SNPs and indels instead; --merge replaces them with variants.vcf.gz "
        "(variants.g.vcf.gz with the gVCF) (+ .tbi).",
        "wgsextract call all --input sample.cram --types snp,indel --merge",
        "wgsextract call all --input sample.cram --types snp,indel,sv,cnv",
    ),
    "call cnv": _h(
        "cnv.vcf.gz (Delly), cnv.cnvpytor.vcf.gz or cnv.spectre.vcf.gz (+ .tbi).",
        "wgsextract call cnv --input sample.cram",
        "wgsextract call cnv --caller cnvpytor --input sample.cram --vcf-input snps.vcf.gz",
        "wgsextract call cnv --input ont.bam --ont",
    ),
    "call sv": _h(
        "sv.vcf.gz (Delly), pbsv.vcf.gz or sniffles.vcf.gz (+ .tbi).",
        "wgsextract call sv --input sample.cram",
        "wgsextract call sv --input hifi.bam --pacbio",
    ),
    "call phase": _h(
        "phased.vcf.gz (+ .tbi) and phased.blocks.tsv; with --haplotag, "
        "haplotagged.bam or .cram (+ index).",
        "wgsextract call phase --input ont.bam --vcf-input clair3.vcf.gz",
        "wgsextract call phase --input hifi.bam --vcf-input calls.vcf.gz --haplotag",
    ),
    "call impute": _h(
        "imputed.vcf.gz (+ .tbi): every imputed record marked INFO/IMP, "
        "low-confidence ones FILTERed ImpLowConf.",
        "wgsextract call impute --input lowpass.bam --chromosomes chr20",
        "wgsextract call impute --vcf-input chip.vcf.gz",
    ),
    "call y": _h(
        "<input stem>_Y.vcf.gz (+ .tbi), or _Y_associated.vcf.gz with "
        "--y-scope associated, or _Y_ybrowse.vcf.gz with --ybrowse (primary Y only).",
        "wgsextract call y --input sample.cram",
        "wgsextract call y --input sample.cram --y-scope associated",
    ),
    "call mt": _h(
        "<input stem>_MT.vcf.gz (+ .tbi).",
        "wgsextract call mt --input sample.cram",
    ),
    "call clair3-onnx": _h(
        "Float32 Clair3 probabilities in NPY format at --output; no VCF.",
        "wgsextract call clair3-onnx --stage pileup --model pileup.onnx "
        "--tensors pileup.npy --output pileup.prediction",
    ),
}
