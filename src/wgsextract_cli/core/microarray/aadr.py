"""Pinned AADR marker panels and allele-aware PLINK/EIGENSTRAT export."""

import contextlib
import gzip
import logging
import os
import re
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from pyliftover import LiftOver

from wgsextract_cli.core import online_only
from wgsextract_cli.core.aadr_resources import (
    aadr_2m_path,
    aadr_ho_1240k_path,
    aadr_legacy_2m_path,
    open_aadr_2m,
    require_aadr_2m,
    require_aadr_ho_1240k,
)
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.chromosomes import aadr_chrom as _chrom_name
from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.liftover_chains import MISSING_CHAIN_HINT
from wgsextract_cli.core.microarray.targets import (
    _VERSION_LINE,
    HG19_TO_HG38_CHAIN,
)
from wgsextract_cli.core.microarray.templates import extract_provenance_line
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import WGSExtractError, run_command


def _write_target(markers: dict[tuple[str, int], str], out: str) -> None:
    """Write and index out through private temporary files, then rename both into
    place; only this run's temporary files are ever removed."""
    import subprocess

    from wgsextract_cli.core.bgzf import bgzip_command
    from wgsextract_cli.core.microarray.templates import chr_to_int

    fd, plain = tempfile.mkstemp(
        prefix=".targets_", suffix=".tab", dir=Path(out).parent
    )
    staged = plain + ".gz"
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(_VERSION_LINE + "#CHROM\tPOS\tID\n")
            for (chrom, pos), rsid in sorted(
                markers.items(), key=lambda m: (chr_to_int(m[0][0]), m[0][1])
            ):
                f.write(f"{chrom}\t{pos}\t{rsid}\n")
        with open(staged, "wb") as gz:
            run_command(bgzip_command("-c", plain), stdout=gz)
        run_command(["tabix", "-f", "-s", "1", "-b", "2", "-e", "2", staged])
        Path(staged).replace(out)
        Path(staged + ".tbi").replace(out + ".tbi")
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(
            f"Could not write the microarray target {out}: {e}"
        ) from e
    finally:
        for path in (plain, staged, staged + ".tbi"):
            Path(path).unlink(missing_ok=True)


AADR_FORMATS = {
    "aadr_1240k": "1240k",
    "aadr_ho": "ho",
    "aadr_1240k+ho": "1240k_ho",
    "aadr_1240k_ho": "1240k_ho",
    "aadr_2m": "2m",
}
_COMPLEMENT = str.maketrans("ACGT", "TGCA")
_BED_CODE = {"2": 0, "1": 2, "0": 3, "9": 1}
_PRIMARY_CHROMS = {*(f"chr{i}" for i in range(1, 23)), "chrX", "chrY"}


@dataclass(frozen=True)
class AADRMarker:
    snp_id: str
    chrom: str
    genetic_position: str
    position: int
    ref: str
    alt: str
    ho: bool | None


def aadr_panel(format_key: str) -> str | None:
    return AADR_FORMATS.get(format_key.strip().lower().replace("-", "_"))


def aadr_markers(panel: str, reflib_dir: str | None = None) -> Iterator[AADRMarker]:
    if panel == "2m":
        with open_aadr_2m(require_aadr_2m(reflib_dir)) as source:
            for line in source:
                snp_id, chrom, genetic, pos, ref, alt = line.split()
                yield AADRMarker(snp_id, chrom, genetic, int(pos), ref, alt, None)
        return
    if panel not in {"1240k", "ho", "1240k_ho"}:
        raise ValueError(f"Unknown AADR panel: {panel}")
    with gzip.open(require_aadr_ho_1240k(reflib_dir), "rt", encoding="utf-8") as source:
        for line in source:
            if line.startswith("#"):
                continue
            snp_id, chrom, genetic, pos, ref, alt, ho = line.split()
            if panel != "ho" or ho == "1":
                yield AADRMarker(snp_id, chrom, genetic, int(pos), ref, alt, ho == "1")


def validate_aadr_sample_id(sample_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,38}", sample_id):
        raise WGSExtractError(
            "--aadr-sample-id must be 1-39 ASCII letters, digits, dots, "
            "underscores or hyphens, starting with a letter or digit."
        )


def find_installed_aadr_ho_1240k(
    roots: Sequence[str | None],
    *,
    exists: Callable[[Path], bool] = Path.is_file,
) -> Path | None:
    """First installed AADR HO/1240K metadata file across ``roots`` in runtime order."""
    for folder in roots:
        if not folder:
            continue
        candidate = aadr_ho_1240k_path(folder)
        if exists(candidate):
            return candidate
    return None


def find_installed_aadr_2m(
    roots: Sequence[str | None],
    *,
    exists: Callable[[Path], bool] = Path.is_file,
) -> Path | None:
    """First installed AADR 2M metadata file across ``roots`` in runtime order."""
    for folder in roots:
        if not folder:
            continue
        for candidate in (aadr_2m_path(folder), aadr_legacy_2m_path(folder)):
            if exists(candidate):
                return candidate
    return None


def find_installed_aadr_chain(
    build: str | None,
    roots: Sequence[str | None],
    *,
    exists: Callable[[Path], bool] = Path.is_file,
) -> Path | None:
    """The bootstrap's GRCh37->GRCh38 chain for GRCh38 AADR projection, from
    the first of ``roots`` holding it."""
    if canonical_build(build or "") != "hg38":
        return None
    for folder in roots:
        if not folder:
            continue
        candidate = Path(folder, HG19_TO_HG38_CHAIN.name)
        if exists(candidate) and online_only.may_read(candidate):
            return candidate
    return None


def aadr_chain(
    build: str | None, outdir: str, reflib_dir: str | None = None
) -> str | None:
    """The chain projecting AADR's GRCh37 markers onto a GRCh38 input, read
    from the reference library (it ships with reference bootstrap v1); the
    same one for calling and reuse."""
    del outdir  # Chains are never fetched beside outputs (#2609).
    build = canonical_build(build or "")
    if build == "hg19":
        return None
    if build != "hg38":
        raise WGSExtractError("AADR export requires a known GRCh37 or GRCh38 build.")
    installed = find_installed_aadr_chain(build, (reflib_dir,))
    if installed is not None:
        return str(installed)
    raise WGSExtractError(
        f"AADR on GRCh38 needs {HG19_TO_HG38_CHAIN.name} in the reference "
        f"library. {MISSING_CHAIN_HINT}"
    )


def aadr_lifter(
    build: str | None, outdir: str, reflib_dir: str | None = None
) -> LiftOver | None:
    chain = aadr_chain(build, outdir, reflib_dir)
    return LiftOver(chain) if chain else None


def _marker_coordinate(
    marker: AADRMarker, lifter: LiftOver | None
) -> tuple[str, int, bool] | None:
    chrom = _chrom_name(marker.chrom)
    if lifter is None:
        return chrom, marker.position, False
    hits = lifter.convert_coordinate("chr" + chrom, marker.position - 1)
    # Never choose arbitrarily between multiple placements or an alternate contig.
    if not hits or len(hits) != 1 or hits[0][0] not in _PRIMARY_CHROMS:
        return None
    return _chrom_name(hits[0][0]), hits[0][1] + 1, hits[0][2] == "-"


def build_aadr_target(
    panels: list[str],
    outdir: str,
    lifter: LiftOver | None,
    base_target: str | None = None,
    *,
    reflib_dir: str | None = None,
) -> str:
    """Use a separate run-local target; never change legacy cached targets."""
    markers: dict[tuple[str, int], str] = {}
    if base_target:
        opener = gzip.open if base_target.endswith((".gz", ".bgz")) else open
        with opener(base_target, "rt", encoding="utf-8") as source:
            for line in source:
                if line.startswith("#") or not line.strip():
                    continue
                chrom, position, snp_id = line.split()[:3]
                normalized = _chrom_name(chrom)
                markers[
                    (
                        chromosome_name(normalized, prefixed=True),
                        int(position),
                    )
                ] = snp_id
    panel = "2m" if "2m" in panels else ("ho" if set(panels) == {"ho"} else "1240k")
    marker_source = aadr_markers(panel, reflib_dir)
    for marker in marker_source:
        coordinate = _marker_coordinate(marker, lifter)
        if coordinate:
            chrom, pos, _inverted = coordinate
            markers.setdefault(("chr" + chrom, pos), marker.snp_id)
    fd, target = tempfile.mkstemp(
        prefix="AADR_targets_", suffix=".tab.gz", dir=scratch_parent(outdir)
    )
    os.close(fd)
    try:
        _write_target(markers, target)
    except BaseException:
        Path(target).unlink(missing_ok=True)
        Path(target + ".tbi").unlink(missing_ok=True)
        raise
    return target


def aadr_vcf_nocalls(vcf: str, outdir: str) -> set[tuple[str, int]]:
    """Only invalidate calls: never undo CombinedKit's quality/no-call decisions."""
    seen: dict[tuple[str, int], str] = {}
    rejected: set[tuple[str, int]] = set()
    with tempfile.TemporaryFile("w+", encoding="utf-8", dir=outdir) as stream:
        run_command(
            ["bcftools", "query", "-f", "%CHROM\t%POS\t[%TGT]\n", vcf],
            stdout=stream,
        )
        stream.seek(0)
        for line in stream:
            chrom, pos, raw = line.rstrip("\n").split("\t")
            key = (_chrom_name(chrom), int(pos))
            genotype = raw.replace("/", "").replace("|", "").upper()
            if len(genotype) == 1:
                genotype *= 2
            if len(genotype) != 2 or not set(genotype) <= set("ACGT"):
                rejected.add(key)
                continue
            genotype = "".join(sorted(genotype))
            if key in seen and seen[key] != genotype:
                rejected.add(key)
            seen[key] = genotype
    return rejected


def _read_calls(combined_kit: str) -> dict[tuple[str, int], str]:
    calls: dict[tuple[str, int], str] = {}
    with open(combined_kit, encoding="utf-8") as source:
        for line in source:
            if line.startswith("#") or not line.strip():
                continue
            _snp_id, chrom, pos, genotype = line.split()[:4]
            key = (_chrom_name(chrom), int(pos))
            # Conflicting records at one position must not silently win.
            if key in calls and calls[key] != genotype:
                calls[key] = "--"
            else:
                calls[key] = genotype
    return calls


def reference_dosage(genotype: str, ref: str, alt: str) -> str:
    """EIGENSTRAT counts reference alleles, not alternate alleles."""
    if len(genotype) == 1:
        genotype *= 2
    if len(genotype) != 2 or not set(genotype) <= {ref, alt}:
        return "9"
    return str(genotype.count(ref))


def write_aadr_outputs(
    panel: str,
    combined_kit: str,
    output_prefix: str,
    *,
    sample_id: str = "sample",
    sex: str = "U",
    lifter: LiftOver | None = None,
    vcf_nocalls: set[tuple[str, int]] | None = None,
    reflib_dir: str | None = None,
    provenance_line: str | None = None,
) -> dict[str, int]:
    """Write one diploid sample, retaining AADR order, alleles and genetic map."""
    validate_aadr_sample_id(sample_id)
    if sex not in {"U", "M", "F"}:
        raise ValueError("AADR sex must be U, M or F")
    if panel == "2m":
        require_aadr_2m(reflib_dir)
    else:
        require_aadr_ho_1240k(reflib_dir)
    calls = _read_calls(combined_kit)
    counts = {"markers": 0, "called": 0, "incompatible": 0}
    suffixes = (".bim", ".fam", ".snp", ".ind", ".geno", ".bed")
    with tempfile.TemporaryDirectory(
        dir=Path(output_prefix).parent, prefix=".aadr_"
    ) as workspace:
        staged = {suffix: Path(workspace) / ("kit" + suffix) for suffix in suffixes}
        with contextlib.ExitStack() as stack:
            bed = stack.enter_context(staged[".bed"].open("wb"))
            bim = stack.enter_context(
                staged[".bim"].open("w", encoding="utf-8", newline="\n")
            )
            geno = stack.enter_context(
                staged[".geno"].open("w", encoding="utf-8", newline="\n")
            )
            snp = stack.enter_context(
                staged[".snp"].open("w", encoding="utf-8", newline="\n")
            )
            bed.write(b"\x6c\x1b\x01")
            markers = aadr_markers(panel, reflib_dir)
            for marker in markers:
                genotype = "--"
                coordinate = _marker_coordinate(marker, lifter)
                if coordinate:
                    chrom, pos, inverted = coordinate
                    genotype = calls.get((chrom, pos), "--")
                    if vcf_nocalls and (chrom, pos) in vcf_nocalls:
                        genotype = "--"
                    if inverted:
                        genotype = genotype.translate(_COMPLEMENT)
                dosage = reference_dosage(genotype, marker.ref, marker.alt)
                counts["markers"] += 1
                counts["called"] += dosage != "9"
                counts["incompatible"] += dosage == "9" and genotype != "--"
                # SNP-major PLINK: first sample in low two bits, padding bits zero.
                bed.write(bytes([_BED_CODE[dosage]]))
                geno.write(dosage + "\n")
                snp.write(
                    f"{marker.snp_id}\t{marker.chrom}\t{marker.genetic_position}\t"
                    f"{marker.position}\t{marker.ref}\t{marker.alt}\n"
                )
                bim.write(
                    f"{marker.chrom}\t{marker.snp_id}\t{Decimal(marker.genetic_position) * 100:f}\t"
                    f"{marker.position}\t{marker.ref}\t{marker.alt}\n"
                )
        sex_code = {"U": 0, "M": 1, "F": 2}[sex]
        staged[".fam"].write_text(
            f"0 {sample_id} 0 0 {sex_code} -9\n", encoding="utf-8", newline="\n"
        )
        staged[".ind"].write_text(
            f"{sample_id}\t{sex}\tUnknown\n", encoding="utf-8", newline="\n"
        )
        prov = provenance_line or extract_provenance_line(combined_kit)
        if prov:
            prov_staged = Path(workspace) / "kit.provenance.txt"
            prov_staged.write_text(
                f"{prov.strip()}\n"
                f"panel={panel}\n"
                f"sample_id={sample_id}\n"
                f"markers={counts['markers']}\n"
                f"called={counts['called']}\n",
                encoding="utf-8",
                newline="\n",
            )
            staged[".provenance.txt"] = prov_staged
        publish_output_set(
            {path: Path(output_prefix + suffix) for suffix, path in staged.items()}
        )
    logging.info("AADR %s: %s", panel, counts)
    return counts
