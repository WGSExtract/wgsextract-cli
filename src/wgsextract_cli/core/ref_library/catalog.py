from __future__ import annotations

import csv
import json
import logging
import os
from collections.abc import Mapping, Sequence
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

from wgsextract_cli import __version__
from wgsextract_cli.core.constants import MODEL_TAGS_BY_CODE
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.utils import WGSExtractError

_ASSETS = absolute_path(__file__).parents[2] / "assets"
_REFERENCE_TERMS_ALIASES = {
    "UU_Cfam_GSD_1.0": "Dog_UU_GSD",
    "Fca126_mat1.0": "Cat_Fca126",
}
_TERMS_FIELDS = (
    "source_url",
    "license",
    "license_url",
    "attribution",
    "restrictions",
    "reason",
)


def _reference_terms() -> dict[str, dict[str, str]]:
    try:
        with (_ASSETS / "resource_terms" / "rights.json").open(encoding="utf-8") as f:
            records = json.load(f)["records"]
    except (OSError, ValueError, KeyError) as error:
        logging.warning("Could not read reference source terms: %s", error)
        return {}
    return {
        code: {key: row[key] for key in _TERMS_FIELDS if key in row}
        for row in records
        if row["catalog"] == "reference"
        for code in row["entries"]
    }


def _int_or_none(text: str | None) -> int | None:
    return int(text) if text and text.isdigit() else None


def _bool_or_none(text: str | None) -> bool | None:
    val = (text or "").strip().lower()
    if val in {"yes", "true", "1"}:
        return True
    if val in {"no", "false", "0"}:
        return False
    return None


_REF_GENOMES_1 = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-genomes-1"
)
_REF_GENOMES_V010 = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/download/v0.1.0"
)

# Exact byte sizes of pinned catalog genome assets, used to disclose
# offline transfer sizes before consent without probing upstream.
PINNED_GENOME_SIZES: Mapping[str, int] = MappingProxyType(
    {
        # reference-genomes-1 (all 20 genome assets)
        f"{_REF_GENOMES_1}/chm13.draft_v0.9.fasta.gz": 805_798_714,
        f"{_REF_GENOMES_1}/chm13.draft_v1.0.fasta.gz": 805_800_240,
        f"{_REF_GENOMES_1}/chm13.draft_v1.1.fasta.gz": 808_068_928,
        f"{_REF_GENOMES_1}/CHM13v11Y.fa.gz": 814_515_928,
        f"{_REF_GENOMES_1}/chm13v2.0.fa.gz": 981_185_361,
        f"{_REF_GENOMES_1}/chm13v2.0_maskedY.fa.gz": 980_387_317,
        f"{_REF_GENOMES_1}/GCA_009914755.4.fna.gz": 959_871_058,
        f"{_REF_GENOMES_1}/GCF_011100685.1_UU_Cfam_GSD_1.0_genomic.fna.gz": 797_803_745,
        f"{_REF_GENOMES_1}/GCF_018350175.1_F.catus_Fca126_mat1.0_genomic.fna.gz": 787_220_705,
        f"{_REF_GENOMES_1}/GRCh37.primary_assembly.genome.fa.gz": 787_368_397,
        f"{_REF_GENOMES_1}/GRCh38.primary_assembly.genome.fa.gz": 798_578_621,
        f"{_REF_GENOMES_1}/hg002xy_v2.7.fasta.gz": 767_708_226,
        f"{_REF_GENOMES_1}/hg002xy_v2.fasta.gz": 817_919_622,
        f"{_REF_GENOMES_1}/hg19.fa.gz": 951_822_138,
        f"{_REF_GENOMES_1}/hg38.fa.gz": 986_299_547,
        f"{_REF_GENOMES_1}/Homo_sapiens.GRCh37.dna.toplevel.fa.gz": 928_902_106,
        f"{_REF_GENOMES_1}/Homo_sapiens.GRCh38.dna.toplevel.fa.gz": 847_661_306,
        f"{_REF_GENOMES_1}/hs37d5.fa.gz": 796_478_636,
        f"{_REF_GENOMES_1}/hs38a.fna.gz": 818_517_951,
        f"{_REF_GENOMES_1}/human_g1k_v37.fasta.gz": 787_384_761,
        # v0.1.0 (all 10 genome assets referenced in seed_genomes.csv)
        f"{_REF_GENOMES_V010}/GRCh38_Verily_v1.genome.fa.gz": 887_918_831,
        f"{_REF_GENOMES_V010}/hg19_WGSE.fa.gz": 881_223_138,
        f"{_REF_GENOMES_V010}/hs37.fa.gz": 883_046_796,
        f"{_REF_GENOMES_V010}/hs38.fa.gz": 791_434_568,
        f"{_REF_GENOMES_V010}/hs38d1.fna.gz": 793_091_743,
        f"{_REF_GENOMES_V010}/hs38d1a.fna.gz": 918_571_700,
        f"{_REF_GENOMES_V010}/hs38d1c.fa.gz": 888_743_565,
        f"{_REF_GENOMES_V010}/hs38d1s.fa.gz": 888_163_850,
        f"{_REF_GENOMES_V010}/hs38d1t.fa.gz": 838_594_016,
        f"{_REF_GENOMES_V010}/hs38DH.fa.gz": 820_495_369,
        # JHU CCB T2T PR1 (THG1243v3; upstream-only passive FTP)
        "ftp://ftp.ccb.jhu.edu/pub/data/Homo_sapiens/PR1/v3.0/Assembly/PR1.fa.gz": 894_597_914,
    }
)


def load_genomes_from_csv(csv_path: str) -> list[dict[str, Any]]:
    if not Path(csv_path).exists():
        return []
    genomes = []
    try:
        with open(csv_path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for raw in reader:
                # Stray spaces in cells (hs38d1a's URL had one) aren't data.
                row = {k: (v or "").strip() for k, v in raw.items() if k}
                code = row.get("Pyth Code") or ""
                url = row.get("URL")
                genomes.append(
                    {
                        "code": code,
                        "tag": row.get("Model Tag") or MODEL_TAGS_BY_CODE.get(code, ""),
                        "source": row.get("Source"),
                        "final": row.get("Final File Name"),
                        "url": url,
                        "label": row.get("Library Menu Label"),
                        "description": row.get("Description", ""),
                        "sn_count": _int_or_none(row.get("SN Count")),
                        "md5": row.get("Signature") or "",
                        # SHA-256 of the file at url, when pinned (our mirrors).
                        "sha256": row.get("SHA256", "").lower(),
                        "size": PINNED_GENOME_SIZES.get(url or ""),
                        # True = Y PARs hard-masked with N; False = Y present & unmasked; None = no Y.
                        "y_par_masked": _bool_or_none(row.get("Y PAR Masked")),
                    }
                )
    except (OSError, csv.Error) as e:
        logging.error(f"Error reading {csv_path}: {e}")
    return genomes


# Fallback when the catalog is missing: our GitHub copies (#701). "md5" is the WGS Extract sequence
# dictionary signature (MD5 of the sorted SN/LN pairs, as calculate_bam_md5
# computes for a BAM header), not a checksum of the file bytes; the catalog
# has it in its Signature column.
FALLBACK_GENOMES: list[dict[str, Any]] = [
    {
        "code": "hg38",
        "tag": "hg38h",
        "source": "GitHub",
        "final": "hg38.fa.gz",
        "url": f"{_REF_GENOMES_1}/hg38.fa.gz",
        "label": "hg38 (YSEQ)",
        "description": "hg38 (@UCSC; used by YSEQ)",
        "md5": "bd894134bddba260df88a90123a2ee9c",
        "sha256": "362592f9bfeda5e761db0ccf6d8fca9988e2a6a4e22071985e4c86e1a53f7b75",
        "size": 986_299_547,
        "y_par_masked": False,
    },
    {
        "code": "hg19",
        "tag": "hg19h",
        "source": "GitHub",
        "final": "hg19.fa.gz",
        "url": f"{_REF_GENOMES_1}/hg19.fa.gz",
        "label": "hg19 (Yoruba; early Dante)",
        "description": "hg19 Yoruba (@UCSC; used by Dante in 2018)",
        "md5": "ee4efe40ebd6f9468dab89963dcc5b65",
        "sha256": "88c00cae833c581536889748a9eb66f20a3ca6fac0323aec68304a6b3a13adff",
        "size": 951_822_138,
        "y_par_masked": False,
    },
    {
        "code": "T2Tv20",
        "tag": "T2T CHM13",
        "source": "GitHub",
        "final": "chm13v2.0_maskedY.fa.gz",
        "url": f"{_REF_GENOMES_1}/chm13v2.0_maskedY.fa.gz",
        "label": "T2T CHM13 v2.0 (masked Y PAR) (Rec)",
        "description": "T2T CHM13 v2.0 (chm13 v1.1; HG002 Y v2.7 with masked PAR; UCSC SN; @AWS)",
        "md5": "ed9f80c8e04c461cba35dd1b85a2e2e8",
        "sha256": "36b83c984efe3db0ad05065e875e72fdcc56ade32b5c61cbffc14698453125a3",
        "size": 980_387_317,
        "y_par_masked": True,
    },
    {
        "code": "hs37d5",
        "tag": "1K37g",
        "source": "GitHub",
        "final": "hs37d5.fa.gz",
        "url": f"{_REF_GENOMES_1}/hs37d5.fa.gz",
        "label": "hs37d5 (Dante) (Rec)",
        "description": "hs37d5 (1K Genome; @US NIH)",
        "md5": "92c90b84dac3d9d8402bf2f2dbe95961",
        "sha256": "97aaa5476c28aec58c4f0e1f561a76cb47fb2157c4e9d5848cdc9700e08f8159",
        "size": 796_478_636,
        "y_par_masked": True,
    },
]


# Pet genomes, added to the catalog when it doesn't list them.
PET_GENOMES: list[dict[str, Any]] = [
    {
        "code": "UU_Cfam_GSD_1.0",
        "tag": "Dog",
        "source": "GitHub",
        "final": "GCF_011100685.1_UU_Cfam_GSD_1.0_genomic.fna.gz",
        "url": f"{_REF_GENOMES_1}/GCF_011100685.1_UU_Cfam_GSD_1.0_genomic.fna.gz",
        "label": "Dog (Canis lupus familiaris) UU_Cfam_GSD_1.0 (NCBI)",
        "description": "Dog reference genome (Canis lupus familiaris; @NCBI UU_Cfam_GSD_1.0)",
        "md5": "567b0b7efc021c69f64fe63d85dbc797",
        "sha256": "a0155bdf0166d4ef89d1f013ed300e79d4e2b26db5c9eee942a14b72e408b98a",
        "size": 797_803_745,
        "y_par_masked": None,
    },
    {
        "code": "Fca126_mat1.0",
        "tag": "Cat",
        "source": "GitHub",
        "final": "GCF_018350175.1_F.catus_Fca126_mat1.0_genomic.fna.gz",
        "url": f"{_REF_GENOMES_1}/GCF_018350175.1_F.catus_Fca126_mat1.0_genomic.fna.gz",
        "label": "Cat (Felis catus) Fca126_mat1.0 (NCBI)",
        "description": "Cat reference genome (Felis catus; @NCBI Fca126_mat1.0)",
        "md5": "492b4726909f048464fdd00232f63f47",
        "sha256": "757c1dacf231e7cf0b4b11ef48988fcab1c25e68352a3c5f36a1d4424c23ab98",
        "size": 787_220_705,
        "y_par_masked": None,
    },
]


def _genome_terms(
    code: str,
    terms_by_code: Mapping[str, dict[str, str]],
    remote_terms: Mapping[str, str] | None = None,
) -> dict[str, str]:
    if remote_terms:
        return dict(remote_terms)
    terms = terms_by_code.get(_REFERENCE_TERMS_ALIASES.get(code, code))
    if terms:
        return dict(terms)
    return {
        "license": "unspecified",
        "reason": "No source-rights record is available for this catalog entry.",
    }


def _remote_genome_is_fresher(
    entry: Mapping[str, Any],
    *,
    catalog_version: str | None,
    app_version: str | None,
) -> bool:
    """Return True when a remote genome entry should override a bundled row."""
    revision = entry.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool) and revision > 1:
        return True
    if not app_version:
        return True
    from wgsextract_cli.core.data_catalog import compare_versions, parse_version

    min_ver = entry.get("min_app_version")
    if isinstance(min_ver, str):
        cmp_min = compare_versions(min_ver, app_version)
        if cmp_min is not None and cmp_min >= 0:
            return True
    if isinstance(catalog_version, str) and parse_version(catalog_version) is not None:
        cmp_cat = compare_versions(catalog_version, app_version)
        if cmp_cat is not None:
            return cmp_cat >= 0
    return False


def merge_genome_catalog(
    bundled: Sequence[Mapping[str, Any]],
    remote_entries: Sequence[Mapping[str, Any]],
    *,
    terms_by_code: Mapping[str, dict[str, str]] | None = None,
    catalog_version: str | None = None,
    app_version: str | None = None,
) -> list[dict[str, Any]]:
    """Merge compatible remote genome entries onto the bundled catalog.

    Existing ``(code, source)`` rows are updated in place only when their
    ``final`` filename matches, preserving catalog ordering and leaving local
    installs untouched. New mirrors are grouped beside their code; new genome
    assemblies are appended.
    """
    terms_lookup = terms_by_code if terms_by_code is not None else _reference_terms()
    merged: list[dict[str, Any]] = []
    for row in bundled:
        copy = dict(row)
        copy["terms"] = (
            dict(row["terms"])
            if isinstance(row.get("terms"), Mapping)
            else _genome_terms(str(row["code"]), terms_lookup)
        )
        merged.append(copy)

    by_pair: dict[tuple[str, str], int] = {
        (str(g["code"]).upper(), str(g.get("source") or "").upper()): idx
        for idx, g in enumerate(merged)
    }
    for entry in remote_entries:
        code = str(entry["code"])
        source = str(entry.get("source") or "")
        final = str(entry["final"])
        pair = (code.upper(), source.upper())
        remote_terms = (
            entry["terms"] if isinstance(entry.get("terms"), Mapping) else None
        )
        if pair in by_pair:
            existing = merged[by_pair[pair]]
            if existing["final"] != final:
                logging.warning(
                    "Ignoring remote catalog entry for %s (%s): filename %s differs from bundled %s.",
                    code,
                    source,
                    final,
                    existing["final"],
                )
                continue
            if not _remote_genome_is_fresher(
                entry, catalog_version=catalog_version, app_version=app_version
            ):
                continue
            for field in (
                "tag",
                "url",
                "label",
                "description",
                "sn_count",
                "md5",
                "sha256",
                "size",
                "y_par_masked",
            ):
                if field in entry and entry[field] is not None:
                    existing[field] = entry[field]
            if remote_terms is not None:
                existing["terms"] = dict(remote_terms)
            continue

        new_row: dict[str, Any] = {
            "code": code,
            "tag": entry.get("tag") or MODEL_TAGS_BY_CODE.get(code, ""),
            "source": source,
            "final": final,
            "url": entry["url"],
            "label": entry["label"],
            "description": entry.get("description", ""),
            "sn_count": entry.get("sn_count"),
            "md5": entry.get("md5") or "",
            "sha256": str(entry["sha256"]).lower(),
            "size": entry.get("size"),
            "y_par_masked": entry.get("y_par_masked"),
            "terms": _genome_terms(code, terms_lookup, remote_terms),
        }
        same_code = [
            idx
            for idx, g in enumerate(merged)
            if str(g["code"]).upper() == code.upper()
        ]
        if same_code:
            insert_at = same_code[-1] + 1
            merged.insert(insert_at, new_row)
            by_pair = {
                (str(g["code"]).upper(), str(g.get("source") or "").upper()): idx
                for idx, g in enumerate(merged)
            }
        else:
            by_pair[pair] = len(merged)
            merged.append(new_row)
    return merged


def _file_stamp(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _configured_catalog_library() -> str | None:
    from wgsextract_cli.core.config import settings

    configured = settings.get("reference_library")
    return configured if isinstance(configured, str) and configured.strip() else None


@cache
def _load_merged_genomes(
    csv_path: str,
    csv_stamp: tuple[int, int, int, int] | None,
    cache_path: str | None,
    cache_stamp: tuple[int, int, int, int] | None,
    app_version: str,
) -> list[dict[str, Any]]:
    del csv_stamp, cache_stamp
    genomes = load_genomes_from_csv(csv_path) or [dict(g) for g in FALLBACK_GENOMES]

    # Append pet genomes if not already present
    for pg in PET_GENOMES:
        if not any(g["final"] == pg["final"] for g in genomes):
            genomes.append(dict(pg))

    terms_by_code = _reference_terms()
    for genome in genomes:
        genome["terms"] = _genome_terms(str(genome["code"]), terms_by_code)

    if cache_path is None:
        return genomes
    from wgsextract_cli.core.data_catalog import (
        compatible_genomes,
        load_cached_catalog,
    )

    remote_catalog = load_cached_catalog(cache_file=Path(cache_path))
    remote_entries = compatible_genomes(remote_catalog, app_version=app_version)
    if not remote_entries:
        return genomes
    return merge_genome_catalog(
        genomes,
        remote_entries,
        terms_by_code=terms_by_code,
        catalog_version=(
            str(remote_catalog["catalog_version"])
            if remote_catalog and remote_catalog.get("catalog_version")
            else None
        ),
        app_version=app_version,
    )


class _AvailableGenomesLoader:
    """Cached accessor merging bundled ``seed_genomes.csv`` with validated cache."""

    def __call__(self, reflib_dir: str | Path | None = None) -> list[dict[str, Any]]:
        from wgsextract_cli.core.data_catalog import active_cache_path

        csv_path = _ASSETS / "reference" / "seed_genomes.csv"
        library = (
            reflib_dir if reflib_dir is not None else _configured_catalog_library()
        )
        cache_file = active_cache_path(library)
        return _load_merged_genomes(
            str(csv_path),
            _file_stamp(csv_path),
            str(cache_file) if cache_file is not None else None,
            _file_stamp(cache_file) if cache_file is not None else None,
            __version__,
        )

    def cache_clear(self) -> None:
        _load_merged_genomes.cache_clear()

    def cache_info(self) -> Any:
        return _load_merged_genomes.cache_info()


_DEFAULT_GENOMES_LOADER = _AvailableGenomesLoader()
get_available_genomes = _DEFAULT_GENOMES_LOADER


def available_genomes_for(
    loader: Any = None, reflib_dir: str | Path | None = None
) -> list[dict[str, Any]]:
    """Call ``loader`` with ``reflib_dir`` when it is the default loader, else zero-arg."""
    fn = get_available_genomes if loader is None else loader
    if reflib_dir is not None and fn is _DEFAULT_GENOMES_LOADER:
        return fn(reflib_dir)
    return list(fn())


def get_genome_status(
    final_name: str, reflib_dir: str, *, require_gzi: bool = False
) -> str:
    """Returns 'installed', 'unindexed', 'incomplete', or 'missing'."""
    if not reflib_dir:
        return "missing"
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.ref_library.assets import reference_genomes_dir

    target_dir = reference_genomes_dir(reflib_dir)
    fasta = Path(target_dir, final_name)

    def exists(path: Path) -> bool:
        return read_scope.may_follow(path) and path.is_file()

    if exists(fasta):
        indexes = [Path(f"{fasta}.fai")]
        if require_gzi and fasta.suffix.lower() in {".gz", ".bgz"}:
            indexes.append(Path(f"{fasta}.gzi"))
        return "installed" if all(exists(index) for index in indexes) else "unindexed"
    if exists(Path(f"{fasta}.partial")):
        return "incomplete"
    return "missing"


class GenomeIdFasta(NamedTuple):
    """The catalog genome a ``--ref`` genome ID names (#2859), the library
    ``ref list`` shows and that genome's FASTA there, installed or not."""

    genome: dict[str, Any]
    library: str
    fasta: Path


def genome_id_fasta(ref: str) -> GenomeIdFasta | None:
    """What ``ref`` names as a genome ID, matched ignoring case as ``ref get``;
    None when ``ref`` is an existing path, which wins over a genome ID of the
    same name, or no catalog genome ID."""
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.paths import expand_path
    from wgsextract_cli.core.ref_library.assets import (
        library_named_by,
        reference_genomes_dir,
    )

    if Path(expand_path(ref)).exists():
        return None
    configured_fasta = settings.get("reference_fasta")
    library = library_named_by(
        configured_fasta if isinstance(configured_fasta, str) else None
    )
    wanted = ref.upper()
    genome = next(
        (
            g
            for g in available_genomes_for(reflib_dir=library)
            if g["code"].upper() == wanted
        ),
        None,
    )
    if genome is None:
        return None
    return GenomeIdFasta(
        genome, library, Path(reference_genomes_dir(library), genome["final"])
    )


def catalog_genome_for(header: str, signature: str | None) -> dict[str, Any] | None:
    """The catalog genome an alignment was made against: the one whose nonempty
    sequence-dictionary signature matches, else the FASTA its header names."""
    from wgsextract_cli.core.ref_library.models import identify_reference

    genomes = get_available_genomes()
    matches = [
        g for g in genomes if signature and g.get("md5") and g["md5"] == signature
    ]
    if matches and len({g["final"] for g in matches}) == 1:
        return matches[0]
    model = identify_reference(header, signature)
    if not model or not model.fasta:
        return None
    return next(
        (
            g
            for g in genomes
            if g["final"] == model.fasta or g["url"].rsplit("/", 1)[-1] == model.fasta
        ),
        None,
    )


def is_y_par_masked(code_or_file: str) -> bool | None:
    """Whether a catalog genome has its Y PAR regions hard-masked with N.

    Returns ``True`` when masked, ``False`` when a Y chromosome is present and
    unmasked, or ``None`` when the assembly has no Y chromosome or isn't in the
    catalog.
    """
    key = Path(code_or_file).name
    for genome in get_available_genomes():
        if genome["final"] == key or genome["code"] == code_or_file:
            return genome.get("y_par_masked")
    return None


def library_mirrors(
    install: str, reflib_dir: str | Path | None = None
) -> Sequence[Mapping[str, str]]:
    genomes = available_genomes_for(get_available_genomes, reflib_dir)
    choice = install.upper()
    # A code names the genome on every mirror that hosts it, in catalog order.
    targets = [g for g in genomes if g["code"].upper() == choice]
    if not targets and choice.isdigit() and 0 < int(choice) <= len(genomes):
        targets = [genomes[int(choice) - 1]]
    if not targets:
        raise WGSExtractError(f"Genome '{install}' not found in library.")
    return targets
