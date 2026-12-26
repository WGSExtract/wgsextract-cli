import gzip
import hashlib
import io
import json
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

import pytest

from scripts.build_microarray_chm13_map import write_site_map
from tests.htslib_helpers import needs_tools
from tests.microarray_template_cache import chm13_site_map_cache_dir
from wgsextract_cli.core.microarray.chm13 import (
    CHM13Catalogue,
    CHM13Names,
    load_chm13_catalogue,
    validate_chm13_alignment_header,
    validate_chm13_reference,
    write_chm13_ploidy,
)
from wgsextract_cli.core.microarray.site_map import _CHROMS, SiteProjection
from wgsextract_cli.core.process_registry import proc_registry
from wgsextract_cli.core.sample_ploidy import _sex_aware
from wgsextract_cli.core.utils import WGSExtractError


def test_packaged_catalogue_loads_and_roundtrips_native_sites() -> None:
    catalogue = load_chm13_catalogue(cache_dir=chm13_site_map_cache_dir())
    mapping = catalogue.mapping
    examples = [
        next(mapping.native_sites()),
        next(mapping.native_range("chrM", 1, catalogue.contigs["chrM"].length)),
    ]
    for chrom, contig in catalogue.contigs.items():
        # Seek to interior samples instead of walking millions of sites.
        for start in (1, contig.length // 3, 2 * contig.length // 3):
            site = next(mapping.native_range(chrom, start, contig.length), None)
            if site is not None:
                examples.append(site)

    for site in examples:
        assert site.target_chrom is not None and site.target_pos is not None
        assert mapping.source_lookup(site.source_chrom, site.source_pos) == site
        assert list(
            mapping.native_range(site.target_chrom, site.target_pos, site.target_pos)
        ) == [site]


# chrY as the official release has it: the PARs (0-8, 75-80) not masked.
_UNMASKED_Y = b"C" * 8 + b"A" * 67 + b"C" * 5


def _catalogue(
    directory: Path,
    *,
    bad_mask: bool = False,
    source_alleles: dict[str, object] | None = None,
    chrY_variants: bool = False,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    alignment = b">rCRS\nA\n>CHM13\nA\n"
    compressed = gzip.compress(alignment, mtime=0)
    alignment_name = (
        "mt-alignment-v1-" + hashlib.sha256(alignment).hexdigest()[:16] + ".fa.gz"
    )
    (directory / alignment_name).write_bytes(compressed)
    lengths = dict.fromkeys(_CHROMS, 100)
    lengths.update(chr1=300, chrY=80, chrM=16569)
    profile = {
        "chrY_PAR_masking": "unmasked" if bad_mask else "masked",
        "contigs": [
            {
                "name": chrom,
                "length": length,
                "md5": (
                    "ec493a132ac4823aa696e37109f64972"
                    if chrom == "chrM"
                    else hashlib.md5(b"A" * length).hexdigest()
                ),
            }
            for chrom, length in lengths.items()
        ],
        "sha256": "0" * 64,
        "fai_sha256": "0" * 64,
        "gzi_sha256": "0" * 64,
        "par_intervals": [
            {"chrom": "chrX", "start0": 0, "end0": 10},
            {"chrom": "chrX", "start0": 90, "end0": 100},
            {"chrom": "chrY", "start0": 0, "end0": 8},
            {"chrom": "chrY", "start0": 75, "end0": 80},
        ],
    }
    if chrY_variants:
        profile["chrY_variants"] = [
            {"masking": "masked", "md5": hashlib.md5(b"A" * 80).hexdigest()},
            {"masking": "unmasked", "md5": hashlib.md5(_UNMASKED_Y).hexdigest()},
        ]
    return write_site_map(
        [
            SiteProjection("chr1", 10, "chr1", 250, False, "mapped", "ref_equal"),
            SiteProjection("chr1", 150, "chr1", 50, True, "mapped", "ref_different"),
            SiteProjection("chr1", 200, None, None, False, "unmapped", "ref_unknown"),
        ],
        lengths,
        lengths,
        directory,
        {
            "markers": {"source_alleles": source_alleles or {}},
            "native_reference": profile,
            "mitochondria": {
                "alignment_file": alignment_name,
                "alignment_sha256": hashlib.sha256(compressed).hexdigest(),
                "alignment_uncompressed_sha256": hashlib.sha256(alignment).hexdigest(),
            },
        },
    )


def test_ploidy_uses_native_par_boundaries_and_haploid_mitochondria(
    tmp_path: Path,
) -> None:
    catalogue = load_chm13_catalogue(_catalogue(tmp_path))
    path = write_chm13_ploidy(
        catalogue, {chrom: chrom for chrom in catalogue.contigs}, tmp_path
    )
    rows = {
        tuple(line.split()) for line in path.read_text(encoding="utf-8").splitlines()
    }
    assert {
        ("chrX", "1", "10", "M", "2"),
        ("chrX", "11", "90", "M", "1"),
        ("chrX", "91", "100", "M", "2"),
        ("chrX", "1", "100", "F", "2"),
        ("chrY", "1", "8", "M", "0"),
        ("chrY", "9", "75", "M", "1"),
        ("chrY", "76", "80", "M", "0"),
        ("chrY", "1", "80", "F", "0"),
        ("chrM", "1", "16569", "M", "1"),
        ("chrM", "1", "16569", "F", "1"),
    } <= rows
    args = ["--ploidy-file", str(path)]
    assert not _sex_aware(args, "chr20")
    assert not _sex_aware(args, "chrM")
    assert _sex_aware(args, "chrX")
    assert _sex_aware(args, None)


def test_catalogue_rejects_a_different_y_masking_profile(tmp_path: Path) -> None:
    with pytest.raises(WGSExtractError, match="PAR masking"):
        load_chm13_catalogue(_catalogue(tmp_path, bad_mask=True))


def test_source_non_snv_exclusions_survive_asset_loading(tmp_path: Path) -> None:
    catalogue = load_chm13_catalogue(
        _catalogue(
            tmp_path,
            source_alleles={
                "non_snv_sites": [["chr1", 10]],
                "non_snv_site_count": 1,
                "non_snv_ids": ["knownIndel"],
                "non_snv_id_count": 1,
            },
        )
    )
    assert catalogue.non_snv_sites == {("chr1", 10)}
    assert catalogue.non_snv_ids == {"knownIndel"}


def test_catalogue_detects_reference_metadata_corruption(tmp_path: Path) -> None:
    manifest = _catalogue(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["provenance"]["native_reference"]["par_intervals"][0]["end0"] = 11
    manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(WGSExtractError, match="manifest SHA256"):
        load_chm13_catalogue(manifest)


def test_catalogue_detects_pinned_alignment_corruption(tmp_path: Path) -> None:
    manifest = _catalogue(tmp_path)
    alignment = next(tmp_path.glob("mt-alignment-v1-*.fa.gz"))
    alignment.write_bytes(alignment.read_bytes() + b"corrupt")
    with pytest.raises(WGSExtractError, match="alignment SHA256"):
        load_chm13_catalogue(manifest)


@pytest.mark.parametrize("chrom", ["chrM", "chrY"])
def test_alignment_cannot_substitute_a_same_length_reference_variant(
    tmp_path: Path, chrom: str
) -> None:
    catalogue = load_chm13_catalogue(_catalogue(tmp_path))
    names = {name: name for name in catalogue.contigs}
    header = "".join(
        f"@SQ\tSN:{name}\tLN:{contig.length}\tM5:{contig.md5}\n"
        for name, contig in catalogue.contigs.items()
    )
    assert validate_chm13_alignment_header(header, catalogue, names) == list(names)
    original = catalogue.contigs[chrom].md5
    bad = header.replace(
        f"SN:{chrom}\tLN:{catalogue.contigs[chrom].length}\tM5:{original}",
        f"SN:{chrom}\tLN:{catalogue.contigs[chrom].length}\tM5:{'0' * 32}",
    )
    with pytest.raises(WGSExtractError, match="reference variant"):
        validate_chm13_alignment_header(bad, catalogue, names)
    with pytest.raises(WGSExtractError, match="reference variant"):
        validate_chm13_alignment_header(
            header.replace(f"\tM5:{original}", ""), catalogue, names
        )


class _FakeFaidxProcess:
    """Minimal completed process stand-in for mocked samtools faidx streams."""

    def __init__(self, payload: bytes) -> None:
        self.pid = 0
        self.returncode = 0
        self.stdin = None
        self.stdout = io.BytesIO(payload)
        self.stderr = None

    def __enter__(self) -> "_FakeFaidxProcess":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stdout.close()

    def poll(self) -> int:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return self.returncode


def test_reference_rejects_same_length_wrong_mitochondrial_sequence(
    tmp_path: Path,
) -> None:
    catalogue = load_chm13_catalogue(_catalogue(tmp_path))
    fasta = tmp_path / "input.fa"
    fasta.write_text(">unused\nA\n", encoding="utf-8")
    Path(str(fasta) + ".fai").write_text(
        "".join(
            f"{chrom}\t{contig.length}\t0\t1\t2\n"
            for chrom, contig in catalogue.contigs.items()
        ),
        encoding="utf-8",
    )

    resolved = str(tmp_path / "resolved-samtools")

    def command(_key: str, args: list[str], **_kwargs: object) -> _FakeFaidxProcess:
        assert args[0] == resolved
        chrom = args[-1]
        return _FakeFaidxProcess(
            f">{chrom}\n{'A' * catalogue.contigs[chrom].length}\n".encode()
        )

    with (
        patch("shutil.which", return_value=None),
        patch("wgsextract_cli.core.dependencies.get_tool_path", return_value=resolved),
        patch.object(proc_registry, "spawn", command),
        pytest.raises(WGSExtractError, match="chrM"),
    ):
        validate_chm13_reference(fasta, catalogue)


def _validate_with_chrY(
    tmp_path: Path, catalogue: CHM13Catalogue, chrY: bytes
) -> CHM13Names:
    fasta = tmp_path / "input.fa"
    fasta.write_text(">unused\nA\n", encoding="utf-8")
    Path(str(fasta) + ".fai").write_text(
        "".join(
            f"{chrom}\t{contig.length}\t0\t1\t2\n"
            for chrom, contig in catalogue.contigs.items()
        ),
        encoding="utf-8",
    )

    def command(_key: str, args: list[str], **_kwargs: object) -> _FakeFaidxProcess:
        chrom = args[-1]
        bases = (
            chrY
            if chrom == "chrY"
            else (b"A" * catalogue.contigs[chrom].length if chrom != "chrM" else b"")
        )
        return _FakeFaidxProcess(f">{chrom}\n".encode() + bases + b"\n")

    with patch.object(proc_registry, "spawn", command):
        return validate_chm13_reference(fasta, catalogue)


def test_2609_the_official_unmasked_chrY_is_accepted_and_must_match_the_alignment(
    tmp_path: Path,
) -> None:
    catalogue = load_chm13_catalogue(_catalogue(tmp_path, chrY_variants=True))
    # chrM's sequence check is covered above; let this run reach chrY.
    catalogue = replace(
        catalogue,
        contigs=MappingProxyType(
            {
                **catalogue.contigs,
                "chrM": replace(
                    catalogue.contigs["chrM"],
                    length=0,
                    md5=hashlib.md5(b"").hexdigest(),
                ),
            }
        ),
    )
    names = _validate_with_chrY(tmp_path, catalogue, _UNMASKED_Y)
    unmasked = hashlib.md5(_UNMASKED_Y).hexdigest()
    assert names.chrY_md5 == unmasked
    assert catalogue.chrY_masking(unmasked) == "unmasked"

    def header(chrY_md5: str) -> str:
        return "".join(
            f"@SQ\tSN:{name}\tLN:{contig.length}\t"
            f"M5:{chrY_md5 if name == 'chrY' else contig.md5}\n"
            for name, contig in catalogue.contigs.items()
        )

    assert validate_chm13_alignment_header(header(unmasked), catalogue, names)
    # A masked-set alignment can't be paired with the unmasked FASTA.
    with pytest.raises(WGSExtractError, match="same chrY"):
        validate_chm13_alignment_header(
            header(catalogue.contigs["chrY"].md5), catalogue, names
        )
    # Any other chrY (an earlier CHM13 Y, for example) is still refused.
    with pytest.raises(WGSExtractError, match="chrY PARs masked or not"):
        _validate_with_chrY(tmp_path, catalogue, b"G" * 80)


def test_2609_a_chrY_variant_list_must_name_the_profiles_masked_chrY(
    tmp_path: Path,
) -> None:
    manifest = _catalogue(tmp_path, chrY_variants=True)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["provenance"]["native_reference"]["chrY_variants"][0]["md5"] = "1" * 32
    manifest.write_bytes(json.dumps(data).encode())
    Path(f"{manifest}.sha256").write_text(
        hashlib.sha256(manifest.read_bytes()).hexdigest() + "\n", encoding="ascii"
    )
    with pytest.raises(WGSExtractError, match="masked variant"):
        load_chm13_catalogue(manifest)


def test_2609_unmasked_chrY_no_calls_chrX_par_sites(tmp_path: Path) -> None:
    """The release's chrY PARs are HG002's own Y, so a male's PAR alleles
    split between chrX and chrY: chrX PAR sites are no-calls there, and
    only there."""
    from wgsextract_cli.commands.microarray import chm13 as command

    catalogue = load_chm13_catalogue(_catalogue(tmp_path, chrY_variants=True))
    sites = {
        position: SiteProjection(
            "chrX", position * 10, "chrX", position, False, "mapped", "ref_equal"
        )
        for position in (5, 50, 95)
    }

    class Mapping:
        def native_range(self, chrom: str, start: int, end: int) -> list:
            assert chrom == "chrX"
            return [site for pos, site in sites.items() if start <= pos <= end]

    catalogue = replace(catalogue, mapping=Mapping())  # type: ignore[arg-type]
    unmasked, masked = CHM13Names(), CHM13Names()
    unmasked.chrY_md5 = hashlib.md5(_UNMASKED_Y).hexdigest()
    masked.chrY_md5 = catalogue.contigs["chrY"].md5
    assert command._unmasked_chrx_par_sites(catalogue, unmasked) == [
        ("chrX", 50),
        ("chrX", 950),
    ]
    assert command._unmasked_chrx_par_sites(catalogue, masked) == []


def test_2609_catalogue_defaults_are_hashable_on_python_3_11() -> None:
    """Python 3.11's dataclass refuses an unhashable default, and a
    mappingproxy is unhashable before 3.12: importing the module failed."""
    from dataclasses import MISSING, fields

    (variants,) = (f for f in fields(CHM13Catalogue) if f.name == "chrY_variants")
    assert variants.default is MISSING and variants.default_factory is not MISSING


@needs_tools("bcftools")
@pytest.mark.parametrize("fasta_chrY", ["masked", "unmasked"])
@pytest.mark.parametrize("vcf_chrY", ["masked", "unmasked"])
def test_2609_vcf_chrY_signature_must_match_the_references_chrY(
    tmp_path: Path, fasta_chrY: str, vcf_chrY: str
) -> None:
    from wgsextract_cli.commands.microarray import chm13 as command

    catalogue = load_chm13_catalogue(_catalogue(tmp_path, chrY_variants=True))
    md5 = {
        "masked": catalogue.contigs["chrY"].md5,
        "unmasked": hashlib.md5(_UNMASKED_Y).hexdigest(),
    }
    names = CHM13Names({chrom: chrom for chrom in catalogue.contigs})
    names.chrY_md5 = md5[fasta_chrY]
    vcf = tmp_path / "in.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        + "".join(
            f"##contig=<ID={chrom},length={contig.length},"
            f"md5={md5[vcf_chrY] if chrom == 'chrY' else contig.md5}>\n"
            for chrom, contig in catalogue.contigs.items()
        )
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    with patch.object(command, "run_pipeline") as extract:
        if fasta_chrY == vcf_chrY:
            command._extract_vcf(str(vcf), "t", "o", catalogue, names, tmp_path)
            extract.assert_called_once()
        else:
            with pytest.raises(WGSExtractError, match="signature mismatch: chrY"):
                command._extract_vcf(str(vcf), "t", "o", catalogue, names, tmp_path)


def _extract_named(tmp_path: Path, contig: str) -> list[str]:
    """Positions extracted for a chrN FASTA from a VCF naming ``contig``."""
    from wgsextract_cli.commands.microarray import chm13 as command

    catalogue = load_chm13_catalogue(_catalogue(tmp_path))
    names = CHM13Names({chrom: chrom for chrom in catalogue.contigs})
    vcf, target, output = (tmp_path / n for n in ("in.vcf", "sites.tsv", "out.vcf.gz"))
    vcf.write_text(
        f"##fileformat=VCFv4.2\n##contig=<ID={contig}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        f"{contig}\t100\t.\tA\tG\t50\tPASS\t.\n",
        encoding="utf-8",
        newline="\n",
    )
    target.write_text("chr1\t100\nchrM\t100\n", encoding="utf-8", newline="\n")
    command._extract_vcf(str(vcf), str(target), str(output), catalogue, names, tmp_path)
    with gzip.open(output, "rt", encoding="utf-8") as lines:
        return [x.split("\t")[1] for x in lines if not x.startswith("#")]


@needs_tools("bcftools")
@pytest.mark.parametrize("contig", ["1", "NC_060925.1", "CP068277.2", "CP068254.1"])
def test_native_vcf_calls_are_kept_under_any_chm13_name(tmp_path, contig):
    assert _extract_named(tmp_path, contig) == ["100"]


@needs_tools("bcftools")
@pytest.mark.parametrize("contig", ["NC_000001.11", "NC_012920.1"])
def test_native_vcf_refuses_another_assemblys_accession(tmp_path, contig):
    with pytest.raises(WGSExtractError, match="signature mismatch"):
        _extract_named(tmp_path, contig)
