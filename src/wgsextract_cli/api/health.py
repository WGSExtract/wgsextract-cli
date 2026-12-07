"""``health``: research-only clinical, pharmacogenomics, genotyping, polygenic
score and panel analyses (not medical advice or diagnosis).

Each operation writes its outputs in ``outdir``, else beside the input:

* ``acmg``: research-only ACMG/AMP classes with fastVEP (opt-in; GRCh38 only).
* ``pgx``: star-allele diplotypes and drug-response phenotypes with PharmCAT.
* ``callability``: coding-exon callability from a sample's gVCF.
* ``cyp2d6``: CYP2D6 star alleles, copy number and hybrids with Cyrius
  (noncommercial use only) and PharmCAT outside call.
* ``smn``: SMN1/SMN2 copy number and SMA carrier screening with
  SMNCopyNumberCaller (not a diagnosis).
* ``hla``: HLA class I and II alleles with T1K and PharmCAT outside call.
* ``repeats``: disease repeat expansions with ExpansionHunter, LongTR or STRkit.
* ``paralogs``: long-read paralogous loci and copy number with Paraphase.
* ``target_cnv``: short-read WGS BED target copy-number screening.
* ``pgs``: local additive polygenic sums (research only).
* ``panel_bed``, ``panel_check``, ``panel_audit``: research gene panels.
"""

from __future__ import annotations

from wgsextract_cli.core.results import CommandResult

from ._runtime import CancelToken, ProgressCallback, execute
from ._specs.health import (
    INDEX_FASTA as INDEX_FASTA,
)
from ._specs.health import (
    INDEX_NAME as INDEX_NAME,
)
from ._specs.health import (
    SEXES as SEXES,
)
from ._specs.health import (
    HealthAcmgParams as HealthAcmgParams,
)
from ._specs.health import (
    HealthCallabilityParams as HealthCallabilityParams,
)
from ._specs.health import (
    HealthCyp2d6Params as HealthCyp2d6Params,
)
from ._specs.health import (
    HealthHlaParams as HealthHlaParams,
)
from ._specs.health import (
    HealthPanelAuditParams as HealthPanelAuditParams,
)
from ._specs.health import (
    HealthPanelBedParams as HealthPanelBedParams,
)
from ._specs.health import (
    HealthPanelCheckParams as HealthPanelCheckParams,
)
from ._specs.health import (
    HealthParalogsParams as HealthParalogsParams,
)
from ._specs.health import (
    HealthPgsParams as HealthPgsParams,
)
from ._specs.health import (
    HealthPgxParams as HealthPgxParams,
)
from ._specs.health import (
    HealthRepeatsParams as HealthRepeatsParams,
)
from ._specs.health import (
    HealthSmnParams as HealthSmnParams,
)
from ._specs.health import (
    HealthTargetCnvParams as HealthTargetCnvParams,
)
from ._specs.health import (
    index_folder as index_folder,
)

__all__ = [
    "HealthAcmgParams",
    "HealthCallabilityParams",
    "HealthCyp2d6Params",
    "HealthHlaParams",
    "HealthPanelAuditParams",
    "HealthPanelBedParams",
    "HealthPanelCheckParams",
    "HealthParalogsParams",
    "HealthPgsParams",
    "HealthPgxParams",
    "HealthRepeatsParams",
    "HealthSmnParams",
    "HealthTargetCnvParams",
    "acmg",
    "callability",
    "cyp2d6",
    "hla",
    "panel_audit",
    "panel_bed",
    "panel_check",
    "paralogs",
    "pgs",
    "pgx",
    "repeats",
    "smn",
    "target_cnv",
]


def acmg(
    params: HealthAcmgParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Research-only ACMG/AMP classification with fastVEP (output roles
    ``acmg_vcf`` and ``acmg_summary``)."""
    from wgsextract_cli.commands.health.acmg import run_acmg

    return execute(params, run_acmg, progress=progress, cancel=cancel, check=check)


def pgx(
    params: HealthPgxParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Run PharmCAT (output roles ``pharmcat_report_html``,
    ``pharmcat_report_json``, ``pharmcat_phenotype_json``)."""
    from wgsextract_cli.commands.health.pharmcat import run_pharmcat

    return execute(params, run_pharmcat, progress=progress, cancel=cancel, check=check)


def callability(
    params: HealthCallabilityParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Assess coding-exon callability from a sample's gVCF (output roles
    ``exon_callability_tsv`` and ``exon_callability_json``)."""
    from wgsextract_cli.commands.health.callability import run_callability

    return execute(
        params, run_callability, progress=progress, cancel=cancel, check=check
    )


def cyp2d6(
    params: HealthCyp2d6Params,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call CYP2D6 star alleles with Cyrius (see ``HealthCyp2d6Params``)."""
    from wgsextract_cli.commands.health.cyp2d6 import run_cyp2d6

    return execute(params, run_cyp2d6, progress=progress, cancel=cancel, check=check)


def smn(
    params: HealthSmnParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call SMN1/SMN2 copy number with SMNCopyNumberCaller (see
    ``HealthSmnParams``)."""
    from wgsextract_cli.commands.health.smn import run_smn

    return execute(params, run_smn, progress=progress, cancel=cancel, check=check)


def target_cnv(
    params: HealthTargetCnvParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Screen BED targets for short-read copy number (see ``HealthTargetCnvParams``)."""
    from wgsextract_cli.commands.health.target_cnv import run_target_cnv

    return execute(
        params, run_target_cnv, progress=progress, cancel=cancel, check=check
    )


def paralogs(
    params: HealthParalogsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Type long-read paralogs with Paraphase (see ``HealthParalogsParams``)."""
    from wgsextract_cli.commands.health.paraphase import run_paraphase

    return execute(params, run_paraphase, progress=progress, cancel=cancel, check=check)


def hla(
    params: HealthHlaParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call HLA class I and II alleles with T1K (see ``HealthHlaParams``)."""
    from wgsextract_cli.commands.health.hla import run_hla

    return execute(params, run_hla, progress=progress, cancel=cancel, check=check)


def repeats(
    params: HealthRepeatsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Size disease short tandem repeats (see ``HealthRepeatsParams``)."""
    from wgsextract_cli.commands.health.repeats import run_str

    return execute(params, run_str, progress=progress, cancel=cancel, check=check)


def pgs(
    params: HealthPgsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Compute an additive polygenic score without imputing missing genotypes."""
    from wgsextract_cli.commands.health.pgs import run_pgs

    return execute(params, run_pgs, progress=progress, cancel=cancel, check=check)


def panel_bed(
    params: HealthPanelBedParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the panel BED (output role ``panel_bed``). ``metrics`` hold the
    target count, bases and fraction of the genome."""
    from wgsextract_cli.commands.health.panel import run_panel_bed

    return execute(params, run_panel_bed, progress=progress, cancel=cancel, check=check)


def panel_check(
    params: HealthPanelCheckParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Validate the panel (``details["valid"]``, ``details["problems"]``) and
    resolve its genes; writes no files. An invalid panel fails with error code
    ``panel_invalid`` and keeps the problems in ``details``."""
    from wgsextract_cli.commands.health._panel_check import run_panel_check

    return execute(
        params, run_panel_check, progress=progress, cancel=cancel, check=check
    )


def panel_audit(
    params: HealthPanelAuditParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write research-only panel audit JSON and a variant table."""
    from wgsextract_cli.commands.health._panel_audit import run_panel_audit

    return execute(
        params, run_panel_audit, progress=progress, cancel=cancel, check=check
    )
