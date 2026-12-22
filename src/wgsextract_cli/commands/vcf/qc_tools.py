"""Former VCF QC definition lookups for pickle compatibility."""

from wgsextract_cli.commands.qc.vcf_tools import _discvrseq_argv as _discvrseq_argv
from wgsextract_cli.commands.qc.vcf_tools import _fresh_tbi as _fresh_tbi
from wgsextract_cli.commands.qc.vcf_tools import _granite_argv as _granite_argv
from wgsextract_cli.commands.qc.vcf_tools import _pedigree_gender as _pedigree_gender
from wgsextract_cli.commands.qc.vcf_tools import (
    _pedigree_has_parents as _pedigree_has_parents,
)
from wgsextract_cli.commands.qc.vcf_tools import (
    _run_granite_with_diploid_fallback as _run_granite_with_diploid_fallback,
)
from wgsextract_cli.commands.qc.vcf_tools import (
    _summarize_granite_json as _summarize_granite_json,
)
from wgsextract_cli.commands.qc.vcf_tools import _variantqc_input as _variantqc_input
from wgsextract_cli.commands.qc.vcf_tools import _variantqc_label as _variantqc_label
from wgsextract_cli.commands.qc.vcf_tools import _vcf_stem as _vcf_stem
from wgsextract_cli.commands.qc.vcf_tools import run_granite_qc as run_granite_qc
from wgsextract_cli.commands.qc.vcf_tools import run_variantqc as run_variantqc
