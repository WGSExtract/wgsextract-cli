"""``typing``: genes and repeats a VCF can't capture, typed from the reads of
a GRCh37/hg19 or GRCh38 BAM or CRAM (indexed; a CRAM needs its reference).

Each writes ``<input stem>.*`` files in ``outdir``, else beside the input:

* ``cyp2d6``: CYP2D6 star alleles, copy number and hybrids with Cyrius
  (``.cyrius.tsv``/``.json``), from the optional ``cyrius`` Pixi environment.
  Cyrius's PolyForm Strict license allows noncommercial use only, and no
  distribution or modification.
* ``smn``: SMN1/SMN2 copy number and SMA carrier status with
  SMNCopyNumberCaller (``.smn.tsv``/``.json``), from the optional ``smn``
  environment. A screening estimate, not a diagnosis.
* ``target_cnv``: screen short-read WGS for copy number over BED intervals
  (``.target-cnv.tsv``). Uses an indexed matching FASTA, with an offline
  baseline and callability mask for GRCh37, GRCh38 and T2T-CHM13v2.0.
* ``paraphase``: copy number and haplotypes for long-read paralog loci
  (``.paraphase.tsv``/``.json`` and raw files), using the opt-in ``paraphase``
  environment. PacBio HiFi or experimental, unvalidated ONT.
* ``hla``: HLA class I and II alleles with T1K (``.t1k_genotype.tsv``,
  ``.t1k_allele.tsv``/``.vcf``), from the optional ``t1k`` environment.
* ``repeats`` (``typing str``): disease repeat expansions (``.str.tsv`` or
  ``.str.parquet``, also in ``details.repeat_calls`` in the result), with
  ExpansionHunter for short reads (``.str.vcf``/``.json``, optional
  ``expansionhunter`` environment) or LongTR for Nanopore and PacBio reads
  (``.str.vcf.gz``, ``longtr`` environment; STRkit's ``.str.vcf`` and
  ``.str.strkit.json`` with ``caller="strkit"``, ``strkit`` environment);
  needs ``ref``.

``cyp2d6`` and ``hla`` also write a PharmCAT outside-call file
(``.cyp2d6.pharmcat.tsv``, ``.hla.pharmcat.tsv``) for ``vcf pharmcat
--outside-call`` when they make a confident call. The genotypes are in the
result's metrics."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.table_writer import FORMATS as FORMATS
from wgsextract_cli.core.table_writer import table_format_type as table_format_type

from ._network import DownloadParams as DownloadParams
from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param as input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.genotyping import SEXES as SEXES
from ._specs.genotyping import TypingCyp2d6Params as TypingCyp2d6Params
from ._specs.genotyping import TypingHlaParams as TypingHlaParams
from ._specs.genotyping import TypingParaphaseParams as TypingParaphaseParams
from ._specs.genotyping import TypingSmnParams as TypingSmnParams
from ._specs.genotyping import TypingStrParams as TypingStrParams
from ._specs.genotyping import TypingTargetCnvParams as TypingTargetCnvParams
from ._specs.genotyping import _TypingParams as _TypingParams


def cyp2d6(
    params: TypingCyp2d6Params,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call CYP2D6 star alleles with Cyrius (see ``TypingCyp2d6Params``)."""
    from wgsextract_cli.commands.genotyping.cyp2d6 import run_cyp2d6

    return execute(params, run_cyp2d6, progress=progress, cancel=cancel, check=check)


def smn(
    params: TypingSmnParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Call SMN1/SMN2 copy number with SMNCopyNumberCaller (see
    ``TypingSmnParams``)."""
    from wgsextract_cli.commands.genotyping.smn import run_smn

    return execute(params, run_smn, progress=progress, cancel=cancel, check=check)


def target_cnv(
    params: TypingTargetCnvParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Screen BED targets for short-read copy number (see ``TypingTargetCnvParams``)."""
    from wgsextract_cli.commands.genotyping.target_cnv import run_target_cnv

    return execute(
        params, run_target_cnv, progress=progress, cancel=cancel, check=check
    )


def paraphase(
    params: TypingParaphaseParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Type long-read paralogs (see ``TypingParaphaseParams``)."""
    from wgsextract_cli.commands.genotyping.paraphase import run_paraphase

    return execute(params, run_paraphase, progress=progress, cancel=cancel, check=check)


def hla(
    params: TypingHlaParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Type HLA genes with T1K (see ``TypingHlaParams``)."""
    from wgsextract_cli.commands.genotyping.hla import run_hla

    return execute(params, run_hla, progress=progress, cancel=cancel, check=check)


def repeats(
    params: TypingStrParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Size disease repeats with ExpansionHunter, LongTR or STRkit (``typing
    str``; see ``TypingStrParams``)."""
    from wgsextract_cli.commands.genotyping.repeats import run_str

    return execute(params, run_str, progress=progress, cancel=cancel, check=check)


__all__ = [
    "TypingCyp2d6Params",
    "TypingHlaParams",
    "TypingParaphaseParams",
    "TypingSmnParams",
    "TypingStrParams",
    "TypingTargetCnvParams",
    "cyp2d6",
    "hla",
    "paraphase",
    "repeats",
    "smn",
    "target_cnv",
]
