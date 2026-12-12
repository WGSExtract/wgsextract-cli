"""``ref``: the reference library: genomes, their indexes and N counts, and
the annotation data and panels other commands read.

``ref`` names a FASTA (``index``, ``count_ns``, ``verify``) or the reference
library folder, or a FASTA inside it; unset, it is config.toml's
``reference_fasta``, else the configured or default library. Installers write
into the library and record what they wrote as the result's outputs::

    api.ref.verify(api.RefVerifyParams(ref=Path("lib/genomes/hs38DH.fa.gz")))
    api.ref.status(api.RefStatusParams()).details["genomes"]
"""

from __future__ import annotations

import os as os
from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.results import CommandResult

from ._clair3_onnx import RefClair3OnnxParams as RefClair3OnnxParams
from ._params import Params as Params
from ._params import param as param
from ._params import with_config_defaults as with_config_defaults
from ._ref_acmg import RefAcmgDataParams as RefAcmgDataParams
from ._ref_genomes import ALIGNER_INDEXES as ALIGNER_INDEXES
from ._ref_genomes import RefCountNsParams as RefCountNsParams
from ._ref_genomes import RefDenseSaParams as RefDenseSaParams
from ._ref_genomes import RefDownloadParams as RefDownloadParams
from ._ref_genomes import RefIndexParams as RefIndexParams
from ._ref_genomes import RefLibraryDeleteParams as RefLibraryDeleteParams
from ._ref_genomes import RefLibraryListParams as RefLibraryListParams
from ._ref_genomes import RefLibraryParams as RefLibraryParams
from ._ref_genomes import RefStatusParams as RefStatusParams
from ._ref_genomes import RefTestGenomeParams as RefTestGenomeParams
from ._ref_genomes import RefVerifyParams as RefVerifyParams
from ._ref_library import _InLibrary as _InLibrary
from ._ref_library import _library_named as _library_named
from ._ref_recheck import RefRecheckParams as RefRecheckParams
from ._ref_resources import BUILDS as BUILDS
from ._ref_resources import GNOMAD_RELEASES as GNOMAD_RELEASES
from ._ref_resources import RefAlphamissenseParams as RefAlphamissenseParams
from ._ref_resources import RefCaddParams as RefCaddParams
from ._ref_resources import RefClinvarParams as RefClinvarParams
from ._ref_resources import RefDbsnpParams as RefDbsnpParams
from ._ref_resources import RefGerpParams as RefGerpParams
from ._ref_resources import RefGnomadParams as RefGnomadParams
from ._ref_resources import RefGtexParams as RefGtexParams
from ._ref_resources import RefPharmgkbParams as RefPharmgkbParams
from ._ref_resources import RefPhylopParams as RefPhylopParams
from ._ref_resources import RefRevelParams as RefRevelParams
from ._ref_resources import RefSpliceaiParams as RefSpliceaiParams
from ._ref_resources import _build_param as _build_param
from ._ref_resources import _delete_param as _delete_param
from ._ref_resources import _Resource as _Resource
from ._ref_ybrowse import RefYbrowseParams as RefYbrowseParams
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.ref import RefAadrParams as RefAadrParams
from ._specs.ref import RefAncestryParams as RefAncestryParams
from ._specs.ref import RefBootstrapParams as RefBootstrapParams
from ._specs.ref import RefCytobandsParams as RefCytobandsParams
from ._specs.ref import RefGeneMapParams as RefGeneMapParams
from ._specs.ref import RefGnomadSvParams as RefGnomadSvParams
from ._specs.ref import RefHaplogrepParams as RefHaplogrepParams
from ._specs.ref import RefImputationParams as RefImputationParams
from ._specs.ref import RefMicroarrayTargetsParams as RefMicroarrayTargetsParams
from ._specs.ref import RefRegulatoryParams as RefRegulatoryParams
from ._specs.ref import RefSomalierParams as RefSomalierParams
from ._specs.ref import RefYleafParams as RefYleafParams


def aadr(
    params: RefAadrParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install the panel; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_aadr

    return execute(params, run_aadr, progress=progress, cancel=cancel, check=check)


def somalier(
    params: RefSomalierParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install the resources; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_somalier

    return execute(params, run_somalier, progress=progress, cancel=cancel, check=check)


def imputation(
    params: RefImputationParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install or delete panel chromosomes; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_imputation

    return execute(
        params, run_imputation, progress=progress, cancel=cancel, check=check
    )


def ancestry(
    params: RefAncestryParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install the resources; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_ancestry_reference

    return execute(
        params, run_ancestry_reference, progress=progress, cancel=cancel, check=check
    )


def gnomad_sv(
    params: RefGnomadSvParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install the tables; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_gnomad_sv

    return execute(params, run_gnomad_sv, progress=progress, cancel=cancel, check=check)


def gtex(
    params: RefGtexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Check or install the pinned GTEx track; output role ``gtex_track``."""
    from wgsextract_cli.commands.ref.gtex import run_gtex

    return execute(params, run_gtex, progress=progress, cancel=cancel, check=check)


def regulatory(
    params: RefRegulatoryParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Check or install the track; output role ``regulatory_track``."""
    from wgsextract_cli.commands.ref.regulatory import run_regulatory

    return execute(
        params, run_regulatory, progress=progress, cancel=cancel, check=check
    )


def ybrowse(
    params: RefYbrowseParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install the snapshot; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_ybrowse

    return execute(params, run_ybrowse, progress=progress, cancel=cancel, check=check)


def yleaf(
    params: RefYleafParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install or delete Yleaf Y-DNA trees and tables; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_yleaf_reference

    return execute(
        params, run_yleaf_reference, progress=progress, cancel=cancel, check=check
    )


def haplogrep(
    params: RefHaplogrepParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install or delete Haplogrep 3 mtDNA trees; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_haplogrep_reference

    return execute(
        params, run_haplogrep_reference, progress=progress, cancel=cancel, check=check
    )


def download(
    params: RefDownloadParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download the file; output role ``download``. Not offered by the server."""
    from wgsextract_cli.commands.ref.core_commands import run_download

    return execute(params, run_download, progress=progress, cancel=cancel, check=check)


def index(
    params: RefIndexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Index the FASTA; output role ``reference_index`` for each file written."""
    from wgsextract_cli.commands.ref.core_commands import run_index

    return execute(params, run_index, progress=progress, cancel=cancel, check=check)


def dense_sa(
    params: RefDenseSaParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Build (output role ``reference_index``), list or delete the FASTA's
    dense suffix-array files."""
    from wgsextract_cli.commands.ref.dense_sa import run_dense_sa

    return execute(params, run_dense_sa, progress=progress, cancel=cancel, check=check)


def clair3_onnx(
    params: RefClair3OnnxParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Export a pinned local Clair3 checkpoint; output role ``onnx_model``."""
    from wgsextract_cli.commands.clair3_onnx import run_export

    return execute(params, run_export, progress=progress, cancel=cancel, check=check)


def count_ns(
    params: RefCountNsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Count the Ns; output roles ``n_counts`` and ``n_bins``."""
    from wgsextract_cli.commands.ref.core_commands import run_count_ns

    return execute(params, run_count_ns, progress=progress, cancel=cancel, check=check)


def verify(
    params: RefVerifyParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Verify the FASTA; a mismatch fails, a missing ``.dict`` is a warning."""
    from wgsextract_cli.commands.ref.core_commands import run_verify

    return execute(params, run_verify, progress=progress, cancel=cancel, check=check)


def library(
    params: RefLibraryParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install ``params.install``; output roles ``reference`` (the FASTA) and
    ``reference_sidecar``. The CLI's menu isn't offered: ``library_list``
    lists the catalog's genomes and ``status`` reports what is installed."""
    from wgsextract_cli.commands.ref.library_commands import run_library

    return execute(params, run_library, progress=progress, cancel=cancel, check=check)


def library_list(
    params: RefLibraryListParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """List the library. ``details`` has ``library``, ``genomes_dir`` (the
    folder its genomes are in), ``genomes`` and ``resources``.

    Each of ``genomes``, in catalog order, has the catalog's ``code``,
    ``label``, ``source`` (the mirror), ``file`` (the name in ``genomes_dir``),
    ``url``, ``terms`` (source, licence, credit and restrictions, or why
    they are unspecified), ``description``, ``sn_count`` (sequences in the FASTA) and
    ``build`` (``hg19``, ``hg38``, ``t2t`` or null), then its ``status``
    (``installed`` with its ``.fai``, ``unindexed``, ``incomplete`` (a
    ``.partial`` download) or ``missing``), ``size_bytes`` (the FASTA or
    partial download with its ``.fai``, ``.gzi`` and ``.dict``; 0 when none)
    and ``size`` (the same, as text), ``remote_bytes`` (the download size, or
    null when not known: cached, or looked up with ``remote_sizes``), and
    whether its ``n_counts`` and a ``vep_cache`` for its assembly are in the
    library. ``resources`` has ``gene_maps``, then per build ``clinvar``,
    ``revel``, ``phylop`` and ``gnomad``, each true when installed. ``text``
    is the CLI's table."""
    from wgsextract_cli.commands.ref.core_commands import run_library_list

    return execute(
        params, run_library_list, progress=progress, cancel=cancel, check=check
    )


def library_delete(
    params: RefLibraryDeleteParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Delete ``params.genome``; nothing installed is no error. ``details``
    has ``library``, ``genomes_dir``, the genome's ``code`` and ``file``,
    ``deleted`` (the paths deleted, the FASTA first) and ``bytes_freed``."""
    from wgsextract_cli.commands.ref.library_commands import run_library_delete

    return execute(
        params, run_library_delete, progress=progress, cancel=cancel, check=check
    )


def status(
    params: RefStatusParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Report the library; the report is the result's ``details``."""
    from wgsextract_cli.commands.ref.status import run_status

    return execute(params, run_status, progress=progress, cancel=cancel, check=check)


def test_genome(
    params: RefTestGenomeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Report, install or delete the test genome. ``details`` has the dataset
    ``library``, ``installed``, ``status`` (``installed``, ``incomplete``
    while a download is partial, else ``missing``) and ``path`` (its
    folder), as afterwards; ``install`` adds ``changed`` (false when it was
    already complete), ``delete`` adds ``deleted`` (the paths deleted) and
    ``bytes_freed``."""
    from wgsextract_cli.commands.ref.mini_genome import run_test_genome

    return execute(
        params, run_test_genome, progress=progress, cancel=cancel, check=check
    )


def recheck(
    params: RefRecheckParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details``: wgsextract.recheck/1. Only ``online=True`` uses the network."""
    from wgsextract_cli.commands.ref.recheck import run_recheck

    return execute(params, run_recheck, progress=progress, cancel=cancel, check=check)


def cytobands(
    params: RefCytobandsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Validate/install UCSC cytobands (output role ``reference_resource``).
    Missing or invalid tables require explicit ``download=True``."""
    from wgsextract_cli.commands.ref.cytobands import run_cytobands

    return execute(params, run_cytobands, progress=progress, cancel=cancel, check=check)


def gene_map(
    params: RefGeneMapParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download the gene maps (output role ``reference_resource``) or delete them."""
    from wgsextract_cli.commands.ref.library_commands import run_gene_map

    return execute(params, run_gene_map, progress=progress, cancel=cancel, check=check)


def clinvar(
    params: RefClinvarParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download ClinVar; output role ``reference_resource`` for each file."""
    from wgsextract_cli.commands.ref.library_commands import run_clinvar

    return execute(params, run_clinvar, progress=progress, cancel=cancel, check=check)


def dbsnp(
    params: RefDbsnpParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download NCBI dbSNP b151 common rsIDs and build their offline SQLite
    lookup index (output role ``reference_resource``), or delete them."""
    from wgsextract_cli.commands.ref.library_commands import run_dbsnp

    return execute(params, run_dbsnp, progress=progress, cancel=cancel, check=check)


def revel(
    params: RefRevelParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download REVEL; output role ``reference_resource`` for each file."""
    from wgsextract_cli.commands.ref.library_commands import run_revel

    return execute(params, run_revel, progress=progress, cancel=cancel, check=check)


def phylop(
    params: RefPhylopParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download PhyloP; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_phylop

    return execute(params, run_phylop, progress=progress, cancel=cancel, check=check)


def gnomad(
    params: RefGnomadParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download or build gnomAD; output role ``reference_resource`` for each file."""
    from wgsextract_cli.commands.ref.library_commands import run_gnomad

    return execute(params, run_gnomad, progress=progress, cancel=cancel, check=check)


def spliceai(
    params: RefSpliceaiParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download SpliceAI; output role ``reference_resource`` for each file."""
    from wgsextract_cli.commands.ref.library_commands import run_spliceai

    return execute(params, run_spliceai, progress=progress, cancel=cancel, check=check)


def alphamissense(
    params: RefAlphamissenseParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download AlphaMissense; output role ``reference_resource`` for each file."""
    from wgsextract_cli.commands.ref.library_commands import run_alphamissense

    return execute(
        params, run_alphamissense, progress=progress, cancel=cancel, check=check
    )


def pharmgkb(
    params: RefPharmgkbParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download PharmGKB; output role ``reference_resource`` for each file."""
    from wgsextract_cli.commands.ref.library_commands import run_pharmgkb

    return execute(params, run_pharmgkb, progress=progress, cancel=cancel, check=check)


def cadd(
    params: RefCaddParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download CADD; output role ``reference_resource`` for each file."""
    from wgsextract_cli.commands.ref.library_commands import run_cadd

    return execute(params, run_cadd, progress=progress, cancel=cancel, check=check)


def gerp(
    params: RefGerpParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download GERP; output role ``reference_resource``."""
    from wgsextract_cli.commands.ref.library_commands import run_gerp

    return execute(params, run_gerp, progress=progress, cancel=cancel, check=check)


def acmg_data(
    params: RefAcmgDataParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Build the databases (output role ``reference_resource`` for each file,
    the GFF3 and ``acmg_data.json``); with ``dry_run``, only the plan in
    ``details``."""
    from wgsextract_cli.commands.ref.acmg_data import run_acmg_data

    return execute(params, run_acmg_data, progress=progress, cancel=cancel, check=check)


def bootstrap(
    params: RefBootstrapParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Install the bootstrap; output role ``reference_resource`` for each file.
    Not offered by the server."""
    from wgsextract_cli.commands.ref.library_commands import run_bootstrap

    return execute(params, run_bootstrap, progress=progress, cancel=cancel, check=check)


def microarray_targets(
    params: RefMicroarrayTargetsParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Build (output role ``reference_resource``) or delete the targets."""
    from wgsextract_cli.commands.ref.library_commands import run_microarray_targets

    return execute(
        params, run_microarray_targets, progress=progress, cancel=cancel, check=check
    )
