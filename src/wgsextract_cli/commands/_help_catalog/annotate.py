"""Help entries for ``annotate``."""

from . import _ANNOTATED, _SCORED, _VCF_IN, CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "annotate chain": _h(
        "chain_annotated.vcf.gz (+ index), chain_annotate.steps.json; "
        "with gtex, chain_gtex_eqtl.tsv (or chain_gtex_eqtl_pairs.tsv); "
        "with --to-table, chain_annotated_variants.tsv (or .parquet) and .sqlite.",
        f"wgsextract annotate chain {_VCF_IN} --annotations clinvar,gnomad "
        "--region chr22:19000000-20000000 --threads 4 --to-table",
    ),
    "annotate alphamissense": _h(
        _SCORED.format(name="alphamissense"),
        f"wgsextract annotate alphamissense {_VCF_IN}",
    ),
    "annotate spliceai": _h(
        _ANNOTATED.format(name="spliceai"),
        f"wgsextract annotate spliceai {_VCF_IN}",
    ),
    "annotate gerp": _h(
        _SCORED.format(name="gerp"),
        f"wgsextract annotate gerp {_VCF_IN}",
    ),
    "annotate cadd": _h(
        _SCORED.format(name="cadd"),
        f"wgsextract annotate cadd {_VCF_IN} --min-score 20",
    ),
    "annotate phylop": _h(
        _SCORED.format(name="phylop"),
        f"wgsextract annotate phylop {_VCF_IN}",
    ),
    "annotate gtex": _h(
        "gtex_eqtl.tsv (SuSiE) or gtex_eqtl_pairs.tsv (significant pairs).",
        f"wgsextract annotate gtex {_VCF_IN}",
        f"wgsextract annotate gtex {_VCF_IN} --pairs Whole_Blood",
    ),
    "annotate regulatory": _h(
        _ANNOTATED.format(name="regulatory"),
        f"wgsextract annotate regulatory {_VCF_IN}",
    ),
    "annotate pharmgkb": _h(
        _ANNOTATED.format(name="pharmgkb"),
        f"wgsextract annotate pharmgkb {_VCF_IN}",
    ),
    "annotate revel": _h(
        _SCORED.format(name="revel"),
        f"wgsextract annotate revel {_VCF_IN}",
    ),
    "annotate gnomad-sv": _h(
        "sv_freq_annotated.vcf.gz (+ .tbi) and sv_freq.tsv.",
        "wgsextract annotate gnomad-sv --vcf-input sniffles.vcf.gz",
    ),
    "annotate gnomad": _h(
        _ANNOTATED.format(name="gnomad")
        + "; with --max-af AF, also gnomad_af_lt_AF.vcf.gz and its "
        ".confidence.tsv table.",
        f"wgsextract annotate gnomad {_VCF_IN} --max-af 0.01",
    ),
    "annotate clinvar": _h(
        "clinvar_annotated.vcf.gz and clinvar_pathogenic.vcf.gz (+ .tbi).",
        f"wgsextract annotate clinvar {_VCF_IN}",
    ),
    "annotate custom": _h(
        "annotated.vcf.gz (+ .tbi).",
        f"wgsextract annotate custom {_VCF_IN} --ann-vcf dbsnp.vcf.gz --cols ID",
    ),
    "annotate vep": _h(
        "<input stem>_vep.vcf.gz (or .tsv/.json with --format), with VEP's summary.",
        "wgsextract annotate vep --input sample.vcf.gz",
        "wgsextract annotate vep --input sample.vcf.gz --assembly GRCh37 --format tab",
    ),
}
