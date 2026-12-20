"""``annotate``: add evidence to a VCF. Annotators take their resource
from the input field, config.toml or the reference library (``ref``).

``vep`` annotates a VCF, BCF, BAM or CRAM, or every such file in a folder.
A BAM or CRAM is first called with bcftools against ``ref``. Each input
gets ``<input stem>_vep.vcf.gz`` (or ``.txt``/``.json`` with ``format``) and
VEP's summary in ``outdir``, else beside the input; an input whose output
already exists is skipped unless ``force``. The result's metrics count the
inputs and how many succeeded, were skipped or failed; any failure fails the
run.

``engine`` picks the annotator: vep-rs (``vep-rs``, the default, which also
runs on Windows) or Ensembl VEP (``ensembl``). Without an engine chosen, a
run that finds only an Ensembl VEP cache keeps using Ensembl VEP and warns
``vep_engine_fallback``. vep-rs has its own cache in
the cache folder's ``vep-rs`` folder, which ``download`` builds from Ensembl's
gene set, sequences and table dumps (with ``variations``, its known variants)
and ``verify`` checks against the builder's checksums. A vep-rs run refuses
options it would ignore (``--custom``, ``--database``) and has no database
fallback. vep-rs alone annotates T2T-CHM13v2.0, from Ensembl's rapid-release
CHM13 gene set (no known variants); ``vep`` takes the assembly from the
reference library's build, else the VCF's contigs. See docs/vep-engines.md.
"""

from __future__ import annotations

from wgsextract_cli.api._runtime import CancelToken, ProgressCallback, execute
from wgsextract_cli.api._specs.annotate import (
    AnnotateAlphamissenseParams as AnnotateAlphamissenseParams,
)
from wgsextract_cli.api._specs.annotate import AnnotateCaddParams as AnnotateCaddParams
from wgsextract_cli.api._specs.annotate import (
    AnnotateChainParams as AnnotateChainParams,
)
from wgsextract_cli.api._specs.annotate import (
    AnnotateClinvarParams as AnnotateClinvarParams,
)
from wgsextract_cli.api._specs.annotate import (
    AnnotateCustomParams as AnnotateCustomParams,
)
from wgsextract_cli.api._specs.annotate import AnnotateGerpParams as AnnotateGerpParams
from wgsextract_cli.api._specs.annotate import (
    AnnotateGnomadParams as AnnotateGnomadParams,
)
from wgsextract_cli.api._specs.annotate import (
    AnnotateGnomadSvParams as AnnotateGnomadSvParams,
)
from wgsextract_cli.api._specs.annotate import AnnotateGtexParams as AnnotateGtexParams
from wgsextract_cli.api._specs.annotate import (
    AnnotatePharmgkbParams as AnnotatePharmgkbParams,
)
from wgsextract_cli.api._specs.annotate import (
    AnnotatePhylopParams as AnnotatePhylopParams,
)
from wgsextract_cli.api._specs.annotate import (
    AnnotateRegulatoryParams as AnnotateRegulatoryParams,
)
from wgsextract_cli.api._specs.annotate import (
    AnnotateRevelParams as AnnotateRevelParams,
)
from wgsextract_cli.api._specs.annotate import (
    AnnotateSpliceaiParams as AnnotateSpliceaiParams,
)
from wgsextract_cli.api._specs.annotate import AnnotateVepParams as AnnotateVepParams
from wgsextract_cli.api._vep_shared import engine_param as engine_param
from wgsextract_cli.core.results import CommandResult

# Keep the public helper in the generated API reference.
engine_param.__module__ = __name__


def custom(
    params: AnnotateCustomParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate; output role ``annotated``, with the record count in its metrics."""
    from wgsextract_cli.commands.annotate.custom import run_annotate

    return execute(params, run_annotate, progress=progress, cancel=cancel, check=check)


def clinvar(
    params: AnnotateClinvarParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate with ClinVar; output roles ``annotated_vcf`` and
    ``clinvar_pathogenic``."""
    from wgsextract_cli.commands.annotate.clinvar_revel import run_clinvar

    return execute(params, run_clinvar, progress=progress, cancel=cancel, check=check)


def revel(
    params: AnnotateRevelParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate with REVEL; output roles ``annotated_vcf`` and, with ``min_score``,
    ``filtered_vcf``."""
    from wgsextract_cli.commands.annotate.clinvar_revel import run_revel

    return execute(params, run_revel, progress=progress, cancel=cancel, check=check)


def gnomad(
    params: AnnotateGnomadParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate with gnomAD; output roles ``annotated_vcf`` and, with ``max_af``,
    ``rare_variants``."""
    from wgsextract_cli.commands.annotate.population import run_gnomad

    return execute(params, run_gnomad, progress=progress, cancel=cancel, check=check)


def gnomad_sv(
    params: AnnotateGnomadSvParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate SVs with gnomAD-SV/gnomAD-LR frequencies; output roles
    ``annotated_vcf`` and ``sv_frequencies`` (the table), with the counts per
    frequency class in the metrics."""
    from wgsextract_cli.commands.annotate.sv_frequency import run_sv_freq

    return execute(params, run_sv_freq, progress=progress, cancel=cancel, check=check)


def pharmgkb(
    params: AnnotatePharmgkbParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate with PharmGKB; output role ``annotated_vcf``."""
    from wgsextract_cli.commands.annotate.splicing import run_pharmgkb

    return execute(params, run_pharmgkb, progress=progress, cancel=cancel, check=check)


def regulatory(
    params: AnnotateRegulatoryParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate GRCh38 variants with local SCREEN cCRE overlap."""
    from wgsextract_cli.commands.annotate.regulatory import run_regulatory

    return execute(
        params, run_regulatory, progress=progress, cancel=cancel, check=check
    )


def gtex(
    params: AnnotateGtexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write exact-ALT GTEx associations without changing the VCF."""
    from wgsextract_cli.commands.annotate.gtex import run_gtex

    return execute(params, run_gtex, progress=progress, cancel=cancel, check=check)


def vep(
    params: AnnotateVepParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate variants with VEP (see ``AnnotateVepParams``)."""
    from wgsextract_cli.commands.annotate.vep import run_vep

    return execute(params, run_vep, progress=progress, cancel=cancel, check=check)


def phylop(
    params: AnnotatePhylopParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate with PhyloP; output roles ``annotated_vcf`` and, with ``min_score``,
    ``filtered_vcf``."""
    from wgsextract_cli.commands.annotate.population import run_phylop

    return execute(params, run_phylop, progress=progress, cancel=cancel, check=check)


def cadd(
    params: AnnotateCaddParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate with CADD; output roles ``annotated_vcf`` and, with ``min_score``,
    ``filtered_vcf``."""
    from wgsextract_cli.commands.annotate.deleteriousness import run_cadd

    return execute(params, run_cadd, progress=progress, cancel=cancel, check=check)


def gerp(
    params: AnnotateGerpParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate with GERP++; output roles ``annotated_vcf`` and, with ``min_score``,
    ``filtered_vcf``."""
    from wgsextract_cli.commands.annotate.deleteriousness import run_gerp

    return execute(params, run_gerp, progress=progress, cancel=cancel, check=check)


def spliceai(
    params: AnnotateSpliceaiParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate with SpliceAI; output role ``annotated_vcf``."""
    from wgsextract_cli.commands.annotate.splicing import run_spliceai

    return execute(params, run_spliceai, progress=progress, cancel=cancel, check=check)


def alphamissense(
    params: AnnotateAlphamissenseParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate with AlphaMissense; output roles ``annotated_vcf`` and, with
    ``min_score``, ``filtered_vcf``."""
    from wgsextract_cli.commands.annotate.splicing import run_alphamissense

    return execute(
        params, run_alphamissense, progress=progress, cancel=cancel, check=check
    )


def chain(
    params: AnnotateChainParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Run the chain; output role ``annotated_vcf``; ``annotations_applied`` is a
    metric."""
    from wgsextract_cli.commands.annotate.chain import run_chain_annotate

    return execute(
        params, run_chain_annotate, progress=progress, cancel=cancel, check=check
    )
