"""Options that a command's default --help leaves out; --help-all shows them.

An option is advanced when most runs never need it: tuning thresholds, files
that are found automatically, and switches for unusual data or setups. The
options stay accepted; only the default help is shorter. Each option is named
by any of its flags.
"""

# Advanced on every command that has them.
COMMON_ADVANCED = frozenset(
    {
        "--qc-min-depth",
        "--confidence-depth",
        "--confidence-gq",
        "--ploidy-file",
        "--ploidy",
        "--ref-vcf-tab",
        "--no-preflight",
    }
)

_ALIGNERS = (
    "--preset",
    "--long-read",
    "--gpu",
    "--no-gpu-memory-check",
    "--native-aligners",
)
_VEP = ("--vep-cache-version", "--vcf-type", "--add-chr", "--vep-args")

ADVANCED_OPTIONS: dict[str, tuple[str, ...]] = {
    "qc segments": (
        "--block-size",
        "--max-gap",
        "--hard-match-snps",
        "--hard-mismatch-snps",
        "--hard-mismatch-rate",
        "--shared-mismatch-rate",
        "--unshared-mismatch-rate",
    ),
    "microarray make": (
        "--indel-manifest",
        "--strand-ambiguous",
        "--resolve-rsids",
        "--quirks",
        "--min-gq",
        "--min-dp",
        "--assume-hom-ref",
        "--exclude-filtered",
        "--call-reasons",
        "--aadr-sample-id",
        "--aadr-sex",
        "--parallel",
    ),
    "reads realign": (*_ALIGNERS, "--input-ref", "--keep-fastq", "--force-extract"),
    "reads align": _ALIGNERS,
    "lineage y": (
        "--pos-file",
        "--tree-file",
        "--min-reads",
        "--base-quality",
        "--base-majority",
        "--min-score",
        "--no-ref-inference",
        "--assume-reference",
    ),
    "lineage y-str": ("--min-reads", "--min-fraction", "--min-mapq"),
    "lineage y-private": (
        "--build",
        "--min-af",
        "--min-alt-reads",
        "--min-qual",
        "--min-mapq",
        "--base-quality",
    ),
    "annotate vep": _VEP,
    "call all": (
        "--cnv-ploidy",
        "--pacbio",
        "--ont",
        "--long-read",
        "--ccs",
        "--tandem-repeats",
    ),
    "vcf trio": ("--min-depth", "--proband-sex"),
    "call small": (
        "--checkpoint",
        "--batch-size",
        "--direct-cram31",
        "--model-type",
        "--no-gpu-memory-check",
    ),
    "dev benchmark": (
        "--seed",
        "--target-count",
        "--dataset-zip",
        "--dataset-url",
        "--dataset-sha256",
        "--dataset-cache-dir",
    ),
    "library examples list": ("--mygenomes-library",),
    "library examples get": ("--aspera-key", "--mygenomes-library"),
    "library examples remove": ("--mygenomes-library",),
    "report-issue": ("--log-lines", "--max-url-length"),
    "ancestry relate": ("--segment-block-size",),
    "ancestry roh": (
        "--imprinted-regions",
        "--min-gq",
        "--flag-terminal-mb",
        "--flag-interstitial-mb",
    ),
    "consensus cfasta": (
        "--uncalled",
        "--min-dp",
        "--min-gq",
        "--include-filtered",
        "--mask",
        "--reference-code",
    ),
    "consensus hfasta": (
        "--uncalled",
        "--het-policy",
        "--min-dp",
        "--min-gq",
        "--include-filtered",
        "--mask",
        "--reference-code",
    ),
    "consensus to-gvcf": (
        "--emit-nocall-blocks",
        "--no-verify-md5",
    ),
    "inspect": (
        "--verify-md5",
        "--no-html",
    ),
    "consensus compare": (
        "--max-mismatches",
        "--no-html",
    ),
    "consensus phase": (
        "--unphased",
        "--no-compress",
        "--no-html",
    ),
    **{
        f"library {name}": ("--mygenomes-library",)
        for name in ("list", "show", "scan", "import", "remove", "set")
    },
    "library add": ("--mygenomes-library", "--kind", "--role"),
}
