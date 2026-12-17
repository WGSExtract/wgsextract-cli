"""Pure Ensembl source URLs, staging paths and checksum manifest reader for vep-rs caches."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.ref_library.download_resume import partial_paths
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.vep_engines import CHM13

_CHROMOSOMES = [str(c) for c in range(1, 23)] + ["X", "Y", "MT"]

# Ensembl's T2T-CHM13v2.0 gene set (GCA_009914755.4) is a rapid release, not
# part of its numbered releases: a GFF3, GTF and proteins, and the genome, each
# folder with an md5sum.txt. It has no table dumps or variation files, and no
# mitochondrial genes (CHM13's own chrM isn't annotated).
_CHM13_ROOT = "rapid-release/species/Homo_sapiens/GCA_009914755.4/ensembl"
_CHM13_GENESET = "2022_07"
_CHM13_STEM = "Homo_sapiens-GCA_009914755.4"

# Ensembl's MySQL table dumps the builder reads: the core tables for MANE,
# xrefs, protein domains and flags, and the variation tables for GENE_PHENO
# and the ClinVar allele columns of known variants.
_CORE_TABLES = (
    "analysis_description", "attrib_type", "external_db", "gene", "meta",
    "object_xref", "protein_feature", "seq_region", "seq_region_attrib",
    "seq_region_synonym", "transcript", "transcript_attrib", "translation",
    "translation_attrib", "xref",
)  # fmt: skip
_VARIATION_TABLES = (
    "attrib_type", "phenotype", "phenotype_feature", "phenotype_feature_attrib",
    "seq_region", "source",
)  # fmt: skip
_GENOME_WIDE_VCFS = (
    "1000GENOMES-phase_3.vcf.gz",
    "{species}_somatic.vcf.gz",
    "{species}_phenotype_associated.vcf.gz",
    "{species}_clinically_associated.vcf.gz",
)


@dataclass(frozen=True)
class _Source:
    """One Ensembl file: where it is and where it goes."""

    url: str
    dest: Path
    # Optional files (absent for some releases or assemblies) only warn.
    optional: bool = False
    # A table dump Ensembl may publish uncompressed (some GRCh37 ones).
    table: bool = False
    # The folder's checksum listing: BSD sums, or md5sum's output.
    listing: str = "CHECKSUMS"


def _chromosomes(assembly: str) -> list[str]:
    """The chromosomes a cache of ``assembly`` has transcripts on."""
    return _CHROMOSOMES[:-1] if assembly == CHM13 else _CHROMOSOMES


def _staged_candidates(source: _Source) -> tuple[Path, ...]:
    return (
        (source.dest, source.dest.with_suffix("")) if source.table else (source.dest,)
    )


def _staged_marker(dest: Path) -> Path:
    return Path(f"{dest}.ok")


def staging_dir_for(species: str, version_dir: Path) -> Path:
    return version_dir.parent.parent / f".download-{species}-{version_dir.name}"


def _chm13_sources(
    mirror_root: str,
    *,
    species: str,
    variations: bool,
    work: Path,
) -> tuple[dict[str, Path], list[_Source]]:
    """The rapid-release files of Ensembl's T2T-CHM13v2.0 gene set."""
    if species != "homo_sapiens":
        raise WGSExtractError(f"{CHM13} is a homo_sapiens assembly.")
    if variations:
        warn(
            "vep_variations_unavailable",
            f"Ensembl publishes no known-variant files for {CHM13} to build "
            "from; the cache has transcripts only.",
        )
    base = f"{mirror_root}/{_CHM13_ROOT}"
    geneset = f"{base}/geneset/{_CHM13_GENESET}"
    files = {
        "gff3": f"{geneset}/{_CHM13_STEM}-{_CHM13_GENESET}-genes.gff3.gz",
        "gtf": f"{geneset}/{_CHM13_STEM}-{_CHM13_GENESET}-genes.gtf.gz",
        "pep": f"{geneset}/{_CHM13_STEM}-{_CHM13_GENESET}-pep.fa.gz",
        "genome": f"{base}/genome/{_CHM13_STEM}-unmasked.fa.gz",
    }
    inputs = {key: work / url.rsplit("/", 1)[1] for key, url in files.items()}
    sources = [
        _Source(url, inputs[key], listing="md5sum.txt") for key, url in files.items()
    ]
    return inputs, sources


def vep_rs_sources(
    mirror_root: str,
    *,
    species: str,
    vep_version: str | int,
    assembly: str,
    variations: bool,
    work: Path,
) -> tuple[dict[str, Path], list[_Source]]:
    """The Ensembl files a vep-rs cache is built from, and the builder's
    inputs among them. GRCh37's files live under pub/grch37, with the
    release-87 gene set Ensembl keeps for it."""
    if assembly == CHM13:
        return _chm13_sources(
            mirror_root, species=species, variations=variations, work=work
        )
    name = species[0].upper() + species[1:]
    grch37 = assembly == "GRCh37"
    base = f"{mirror_root}/{'grch37/' if grch37 else ''}release-{vep_version}"
    genes = "87" if grch37 else str(vep_version)
    db = f"{vep_version}_{'37' if grch37 else '38'}"
    gff3 = work / f"{name}.{assembly}.{genes}.gff3.gz"
    pep = work / f"{name}.{assembly}.pep.all.fa.gz"
    genome = work / f"{name}.{assembly}.dna.primary_assembly.fa.gz"
    sources = [
        _Source(f"{base}/gff3/{species}/{gff3.name}", gff3),
        _Source(f"{base}/fasta/{species}/pep/{pep.name}", pep),
        _Source(f"{base}/fasta/{species}/dna/{genome.name}", genome),
    ]
    core, variation = work / "core_dumps", work / "variation_dumps"
    sources += [
        _Source(
            f"{base}/mysql/{species}_core_{db}/{t}.txt.gz",
            core / f"{t}.txt.gz",
            table=True,
        )
        for t in _CORE_TABLES
    ]
    # The gene phenotype counts (GENE_PHENO) come from the variation tables.
    sources += [
        _Source(
            f"{base}/mysql/{species}_variation_{db}/{t}.txt.gz",
            core / f"{t}.txt.gz",
            table=True,
        )
        for t in ("phenotype", "phenotype_feature")
    ]
    inputs = {"gff3": gff3, "pep": pep, "genome": genome, "core": core}
    if variations:
        sources += [
            _Source(
                f"{base}/mysql/{species}_variation_{db}/{t}.txt.gz",
                variation / f"{t}.txt.gz",
                table=True,
            )
            for t in _VARIATION_TABLES
        ]
        vcfs = work / "variation_vcfs"
        names = [f"{species}-chr{c}.vcf.gz" for c in _CHROMOSOMES]
        names += [n.format(species=species) for n in _GENOME_WIDE_VCFS]
        for vcf in names:
            # A chromosome's VCF is required; the builder reads it without
            # its index, and the genome-wide files are extras.
            required = vcf.startswith(f"{species}-chr")
            for file, optional in ((vcf, not required), (vcf + ".csi", True)):
                url = f"{base}/variation/vcf/{species}/{file}"
                sources.append(_Source(url, vcfs / file, optional))
        inputs |= {"variation": variation, "vcfs": vcfs}
    return inputs, sources


def staged_verification_paths_for(
    *,
    species: str,
    vep_version: str | int,
    assembly: str,
    variations: bool,
    version_dir: Path,
    mirror: str,
) -> list[Path]:
    """The installer's completed files and possible resume files."""
    _, sources = vep_rs_sources(
        mirror,
        species=species,
        vep_version=vep_version,
        assembly=assembly,
        variations=variations,
        work=staging_dir_for(species, version_dir),
    )
    paths: list[Path] = []
    for source in sources:
        for path in _staged_candidates(source):
            marker = _staged_marker(path)
            if path.is_file() and marker.is_file():
                paths.extend((path, marker))
            paths.extend((manifest_path(path), *partial_paths(path)))
    return paths


def checksum_entries(
    manifest: Path, *, max_bytes: int | None = None
) -> list[tuple[str, str]]:
    entries = []
    with reference_read(manifest), manifest.open("rb") as stream:
        data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
    if max_bytes is not None and len(data) > max_bytes:
        raise ValueError(f"{manifest} exceeds the offline planning limit.")
    for line in data.decode("utf-8").splitlines():
        if not line.strip():
            continue
        expected, sep, name = line.partition("  ")
        rel = Path(name)
        if (
            not sep
            or len(expected) != 64
            or rel.is_absolute()
            or rel.drive
            or ".." in rel.parts
        ):
            raise WGSExtractError(f"{manifest} has a malformed entry: {line!r}.")
        entries.append((expected, name))
    if not entries:
        raise WGSExtractError(f"{manifest} lists no files; build the cache again.")
    return entries
