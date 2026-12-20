"""Run the selected small-variant caller without changing its outputs."""

from wgsextract_cli.api._specs.call_variants import (
    CallSmallParams,
    VcfClair3Params,
    VcfDeepvariantParams,
    VcfFreebayesParams,
    VcfGatkParams,
)
from wgsextract_cli.commands.call.bcftools import run_small_variants
from wgsextract_cli.commands.call.clair3 import run_clair3
from wgsextract_cli.commands.call.deepvariant import run_deepvariant
from wgsextract_cli.commands.call.freebayes import run_freebayes
from wgsextract_cli.commands.call.gatk import run_gatk


def run_small(params: CallSmallParams) -> None:
    params.preflight()
    caller = params.backend_params()
    if isinstance(caller, VcfFreebayesParams):
        run_freebayes(caller)
    elif isinstance(caller, VcfGatkParams):
        run_gatk(caller)
    elif isinstance(caller, VcfDeepvariantParams):
        run_deepvariant(caller)
    elif isinstance(caller, VcfClair3Params):
        run_clair3(caller)
    else:
        run_small_variants(caller)
