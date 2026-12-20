"""``lookup``: inspect one sample's variants or one gene from local files.

``variant`` reads local files only (the input VCF, its reference evidence and
the sample's personal report) and writes nothing::

    res = api.lookup.variant(api.LookupVariantParams(input=Path("s.vcf.gz"), rsid="rs429358"))
    res.details["site"]["status"]   # confident_call, confident_reference, ...

``gene`` summarises one gene's transcripts, annotated variants and exon depth.
See docs/lookup.md and docs/variants.md.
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
from ._shared import optional_input_param as optional_input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._specs.lookup import _BUILDS as _BUILDS
from ._specs.lookup import GENE_EXPORTS as GENE_EXPORTS
from ._specs.lookup import LookupGeneParams as LookupGeneParams
from ._specs.lookup import LookupVariantParams as LookupVariantParams

__all__ = ["LookupGeneParams", "LookupVariantParams", "gene", "variant"]


def variant(
    params: LookupVariantParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details`` is the ``wgsextract.lookup/1`` document: ``resolution``
    (and its ``candidates`` when the identifier is ambiguous), ``site`` or
    ``region`` (genotype, ``status`` and evidence state, calls),
    ``interpretation`` (report findings, section states) and ``resources``."""
    from wgsextract_cli.commands.lookup.variant import run_lookup

    return execute(params, run_lookup, progress=progress, cancel=cancel, check=check)


def gene(
    params: LookupGeneParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Summarise one gene from local data.

    ``details`` is the ``wgsextract.gene/1`` document: ``gene`` (span),
    ``transcripts``, ``variants`` (rows with the page ``filters`` they pass),
    ``coverage`` (gene, bins and exons against ``threshold``) and
    ``notices`` naming the command that provides what is missing.
    """
    from wgsextract_cli.commands.lookup.gene import run_gene

    return execute(params, run_gene, progress=progress, cancel=cancel, check=check)
