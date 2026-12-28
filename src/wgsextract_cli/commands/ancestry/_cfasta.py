"""`ancestry admixture`'s consensus FASTA (cFASTA, ``.cfa``) input, and the
route painting takes from a BAM/CRAM or gVCF to one.

A cFASTA (docs/consensus-fasta.md) keeps reference coordinates and
writes one character per position: a concrete base for a homozygous call
(the reference base where the gVCF called the position callable reference),
an IUPAC two-base code for a heterozygous SNV, and ``N`` or a deletion code
where there is no SNV call. So unlike a variants-only VCF it tells hom-ref
from unread at every reference site.

Painting reads its genotypes from the sample's cFASTA: a BAM/CRAM goes BAM ->
gVCF -> cFASTA and a gVCF goes gVCF -> cFASTA, by ``consensus cfasta``, and a
cFASTA already in the output folder or beside the input is reused, so the
slow gVCF call happens once per sample. A BAM/CRAM too shallow for diploid
calls doesn't take this route (admixture.py).
"""

from __future__ import annotations

__lazy_modules__ = ["numpy"]

import logging
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import numpy as np

from wgsextract_cli.core import ancestry, ancestry_reference
from wgsextract_cli.core.builds import build_from_chr1_length
from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.raw.consensus_codes import decode_consensus_base
from wgsextract_cli.core.reference_resolver import read_fai_lengths
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import WGSExtractError, popen

if TYPE_CHECKING:
    from wgsextract_cli.api._specs.ancestry import AncestryAdmixtureParams

    from .admixture import Genotypes

SUFFIXES: Final = (".cfa", ".cfa.gz", ".cfa.bgz")
ROLE: Final = "consensus_fasta"
# cFASTA characters that carry no SNV genotype: unread, or a deletion.
_NO_CALL: Final = frozenset("N-BDHV")


def is_cfasta(path: str | Path) -> bool:
    return str(path).lower().endswith(SUFFIXES)


def cfasta_genotypes(
    path: str,
    reference: ancestry_reference.SiteReference,
    work: Path,
    *,
    build: str | None = None,
) -> Genotypes:
    """The sample's genotypes at the reference sites, from its cFASTA (which
    needs its ``.fai``, and ``.gzi`` when bgzipped, as ``consensus cfasta``
    writes them)."""
    from .admixture import Genotypes

    lengths = read_fai_lengths(path)
    if not lengths:
        raise WGSExtractError(
            f"{Path(path).name} has no .fai index beside it; index it with "
            "'samtools faidx', or make it again with 'wgsextract consensus cfasta'."
        )
    build = build or build_from_chr1_length(lengths) or ""
    if not build:
        raise WGSExtractError(
            f"{Path(path).name}'s chr1 length doesn't match a known build; pass --build."
        )
    sites = reference.sites(build)
    chr_prefix = "chr1" in lengths
    wanted: dict[str, list[int]] = {}
    with (work / "cfasta-sites.txt").open("w", encoding="utf-8", newline="\n") as f:
        for i, (chrom, pos) in enumerate(zip(sites.chrom, sites.pos, strict=True)):
            contig = chromosome_name(str(int(chrom)), prefixed=chr_prefix)
            if contig in lengths and pos <= lengths[contig]:
                region = f"{contig}:{pos}-{pos}"
                if region not in wanted:
                    f.write(region + "\n")
                wanted.setdefault(region, []).append(i)
    if not wanted:
        raise WGSExtractError(
            f"{Path(path).name} has none of the autosomes; ancestry needs them."
        )
    logging.info(
        f"Reading {Path(path).name} at {len(wanted):,} ancestry sites ({build})..."
    )
    dosages: dict[int, int] = {}
    command = ["samtools", "faidx", path, "-r", str(work / "cfasta-sites.txt")]
    with (
        tempfile.TemporaryFile(dir=work) as errors,
        popen(command, stdout=subprocess.PIPE, stderr=errors, text=True) as proc,
    ):
        assert proc.stdout is not None
        region = ""
        for line in proc.stdout:
            line = line.strip()
            if line.startswith(">"):
                region = line[1:]
                continue
            code = line[:1].upper()
            if not code or code in _NO_CALL:
                continue
            alleles = decode_consensus_base(code)
            for i in wanted.get(region, ()):
                if set(alleles) <= {sites.ref[i], sites.alt[i]}:
                    dosages[i] = alleles.count(sites.alt[i])
        proc.wait()
        errors.seek(0)
        stderr = errors.read().decode(errors="replace")
    if proc.returncode:
        raise WGSExtractError(
            f"samtools faidx failed on {Path(path).name}: {stderr[-800:]}"
        )
    order = sorted(dosages)
    return Genotypes(
        rows=sites.index[order],
        likelihoods=ancestry.hard_call_likelihoods(
            np.array([dosages[i] for i in order], dtype=np.int64)
        ),
        build=build,
        method="consensus FASTA (cFASTA) calls",
        sites_available=len(sites.pos),
    )


def _sidecar_indexes_allowed(path: Path) -> bool:
    """Every index file the cFASTA reader will open must stay inside ``read_scope``."""
    from wgsextract_cli.core import read_scope

    fai = Path(f"{path}.fai")
    if not read_scope.may_follow(fai):
        return False
    gzi = Path(f"{path}.gzi")
    if (
        str(path).lower().endswith((".gz", ".bgz")) or gzi.exists() or gzi.is_symlink()
    ) and not read_scope.may_follow(gzi):
        return False
    return True


def find_existing_cfasta(
    path: str,
    outdir: Path,
    *,
    ref: str | Path | None = None,
    sample: str | None = None,
    require_provenance: bool = False,
) -> Path | None:
    """Return an up-to-date whole-genome ``<stem>.cfa.gz`` in ``outdir`` or
    beside ``path`` when one already exists within read_scope, else ``None``.

    When ``require_provenance`` is True (automatic non-paint reuse), only a
    manifest-verified ``"match"`` against ``path`` and ``ref`` is accepted so
    an untracked file from another same-named alignment in a shared output
    folder can never be misattributed. A selected gVCF sample always needs
    a manifest identifying the sample used to produce the consensus.
    """
    from wgsextract_cli.commands.consensus.cfasta import (
        _manifest_status_for_source,
        _strip_raw_suffixes,
    )
    from wgsextract_cli.core import read_scope

    stem = _strip_raw_suffixes(path)
    source = Path(path)
    ref_path = Path(ref) if ref else None
    if require_provenance and (ref_path is None or not ref_path.is_file()):
        return None
    for folder in dict.fromkeys((outdir, source.parent)):
        found = folder / f"{stem}.cfa.gz"
        if not (
            read_scope.may_follow(found)
            and _sidecar_indexes_allowed(found)
            and found.is_file()
            and read_fai_lengths(found)
        ):
            continue
        status = _manifest_status_for_source(
            found,
            source,
            ref=ref_path,
            sample=sample,
            require_whole_genome_uncalled_n=True,
        )
        if status == "match":
            return found
        if (
            not require_provenance
            and sample is None
            and status == "untracked"
            and int(found.stat().st_mtime) >= int(source.stat().st_mtime)
        ):
            return found
    return None


def routed_cfasta(params: AncestryAdmixtureParams, path: str, outdir: Path) -> str:
    """The cFASTA of the BAM/CRAM or gVCF at ``path``: one already in
    ``outdir`` or beside the input, else made with ``consensus cfasta`` (which
    calls a BAM/CRAM's gVCF first)."""
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.api._specs.consensus import ConsensusCfastaParams
    from wgsextract_cli.commands.consensus.cfasta import (
        _strip_raw_suffixes,
        run_to_fasta,
    )
    from wgsextract_cli.core.input_kinds import input_kind
    from wgsextract_cli.core.vcf_samples import list_samples, vcf_sample_index

    sample = None
    if input_kind(path) == "vcf":
        names = list_samples(path)
        sample = names[vcf_sample_index(names, params.sample, path=path)]
        current_result().add_metrics(vcf_sample=sample, vcf_multisample=len(names) > 1)
    found = find_existing_cfasta(path, outdir, ref=params.ref, sample=sample)
    if found is not None:
        logging.info(f"Reading from the existing consensus FASTA {found.name}.")
        current_result().add_input(found, ROLE)
        return str(found)
    stem = _strip_raw_suffixes(path)
    logging.info(
        f"Painting reads the sample's consensus FASTA; making {stem}.cfa.gz "
        f"from {Path(path).name} first (BAM/CRAM -> snp.indel.cnv.g.vcf -> cFASTA). "
        "This is kept and reused by later runs."
    )
    given: dict[str, Any] = {
        "input": Path(path),
        "ref": params.ref,
        "outdir": outdir,
        "threads": params.threads,
        "sample": sample if sample is not None else params.sample,
        "uncalled": "n",
    }
    # The nested run records into this command's result, which keeps the
    # cFASTA and gVCF it writes as outputs with their lineage; its metrics
    # describe consensus cfasta, not ancestry, and would make a first run's
    # manifest differ from a later one that reuses the file, so they are
    # dropped.
    result = current_result()
    metrics = dict(result.metrics)
    try:
        run_to_fasta(with_config_defaults(ConsensusCfastaParams(**given), keep=given))
    finally:
        result.metrics.clear()
        result.add_metrics(**metrics)
    for record in reversed(result.outputs):
        if record.role == ROLE:
            return str(record.path)
    raise WGSExtractError("Making the consensus FASTA wrote no file.")
