"""``lookup``: one sample's genotype, evidence state and existing results at
an rsID, a build-qualified locus or a gene.

Reads only local files: the input VCF (variants-only or gVCF), its reference
evidence and the sample's personal report. Writes nothing::

    res = api.lookup.lookup(api.LookupParams(input=Path("s.vcf.gz"), rsid="rs429358"))
    res.details["site"]["status"]   # confident_call, confident_reference, ...

See docs/lookup.md.
"""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError as UsageError

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import confidence_depth_param as confidence_depth_param
from ._shared import confidence_gq_param as confidence_gq_param
from ._shared import input_param as input_param
from ._shared import ref_param as ref_param
from ._specs.lookup import _BUILDS as _BUILDS
from ._specs.lookup import LookupParams as LookupParams

__all__ = ["LookupParams", "lookup"]


def lookup(
    params: LookupParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details`` is the ``wgsextract.lookup/1`` document: ``resolution``
    (and its ``candidates`` when the identifier is ambiguous), ``site`` or
    ``region`` (genotype, ``status`` and evidence state, calls),
    ``interpretation`` (report findings, section states) and ``resources``."""
    from wgsextract_cli.commands.lookup import run_lookup

    return execute(params, run_lookup, progress=progress, cancel=cancel, check=check)
