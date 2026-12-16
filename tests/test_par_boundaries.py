"""Regression tests for consolidated pseudoautosomal (PAR1/PAR2) boundaries (#2756)."""

from __future__ import annotations

from pathlib import Path

import pytest

from wgsextract_cli.core import sample_ploidy, sex_inference
from wgsextract_cli.core.microarray import raw_parse, templates
from wgsextract_cli.core.raw import dfasta_info
from wgsextract_cli.core.ref_library import processing

_PACKAGED_TEMPLATES = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "wgsextract_cli"
    / "assets"
    / "microarray"
    / "raw_file_templates"
)

# The four 23andMe V2 (NCBI36/hg18) chrX PAR2 markers that fall inside NCBI36
# PAR2 (154,584,238..154,913,754) but below GRCh37 PAR2 (154,931,044..155,260,560).
_V2_NCBI36_ONLY_PAR2_MARKERS: tuple[tuple[str, int, str], ...] = (
    ("rs17653586", 154_657_830, "AA"),
    ("rs1764581", 154_685_032, "CC"),
    ("rs6567787", 154_745_988, "GG"),
    ("rs5983854", 154_871_186, "TT"),
)


def test_23andme_v2_packaged_body_contains_ncbi36_par2_markers() -> None:
    """Confirm the four NCBI36-only PAR2 markers exist in the shipped 23andMe_V2 body."""
    fmt = templates.get_template_format("23andMe_V2")
    assert fmt is not None
    assert fmt.get("build") == "NCBI36"
    _, bodies = templates._resolve_templates_for_format(
        _PACKAGED_TEMPLATES, "23andMe_V2", fmt
    )
    wanted = {rsid for rsid, _, _ in _V2_NCBI36_ONLY_PAR2_MARKERS}
    found: dict[str, tuple[str, int]] = {}
    for body in bodies:
        for rsid, chrom, pos in templates.template_rows("23andMe_V2", body):
            if rsid in wanted:
                found[rsid] = (chrom, int(pos))
    assert found == {rsid: ("X", pos) for rsid, pos, _ in _V2_NCBI36_ONLY_PAR2_MARKERS}


def test_23andme_v2_male_ncbi36_par2_markers_are_written_diploid(
    tmp_path: Path,
) -> None:
    """Male 23andMe V2 export must write all 4 NCBI36 PAR2 markers as diploid (2 letters)."""
    # Build a minimal 23andMe_V2 template containing the 4 NCBI36 PAR2 markers
    # plus 120 homozygous non-PAR X markers so the kit is identified as male.
    tmpl_root = tmp_path / "raw_file_templates"
    (tmpl_root / "head").mkdir(parents=True)
    (tmpl_root / "body").mkdir()
    (tmpl_root / "head" / "23andMe_V2.txt").write_text(
        "# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8"
    )

    body_lines: list[str] = []
    kit_lines: list[str] = ["# rsid\tchromosome\tposition\tgenotype\n"]
    for i in range(120):
        rsid = f"rs_nonpar_{i}"
        pos = 10_000_000 + i * 1_000
        body_lines.append(f"{rsid}\tX\t{pos}\n")
        kit_lines.append(f"{rsid}\tX\t{pos}\tAA\n")
    for rsid, pos, gt in _V2_NCBI36_ONLY_PAR2_MARKERS:
        body_lines.append(f"{rsid}\tX\t{pos}\n")
        kit_lines.append(f"{rsid}\tX\t{pos}\t{gt}\n")

    (tmpl_root / "body" / "23andMe_V2.txt").write_text(
        "".join(body_lines), encoding="utf-8"
    )
    kit_path = tmp_path / "male_kit.txt"
    kit_path.write_text("".join(kit_lines), encoding="utf-8")
    out_path = tmp_path / "out_23andMe_V2.txt"

    # Without a lift chain, convert_to_vendor_format matches markers by rsID
    # and writes them at the template's NCBI36 coordinates.
    templates.convert_to_vendor_format(
        "23andMe_V2", str(kit_path), str(out_path), str(tmp_path)
    )

    emitted: dict[str, str] = {}
    for line in out_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or not line.strip():
            continue
        rsid, _chrom, _pos_str, gt = line.split("\t")
        emitted[rsid] = gt

    # Non-PAR male chrX markers must still be written haploid (1 letter).
    assert emitted["rs_nonpar_0"] == "A"
    assert emitted["rs_nonpar_119"] == "A"

    # All four NCBI36 PAR2 markers must stay diploid (2 letters), NOT collapsed to 1 letter.
    for rsid, _pos, expected_gt in _V2_NCBI36_ONLY_PAR2_MARKERS:
        assert emitted[rsid] == expected_gt, (
            f"Male 23andMe_V2 PAR2 marker {rsid} was written as {emitted[rsid]!r} "
            f"instead of diploid {expected_gt!r}"
        )


@pytest.mark.parametrize("unknown_build", [None, "", "unknown", "GRCh39", "T2T PR1"])
@pytest.mark.parametrize("pos", [150_000, 155_000_000])
def test_raw_parse_unknown_build_does_not_fallback_to_hg19_par(
    unknown_build: str | None, pos: int
) -> None:
    """raw_parse.is_x_par must classify chrX on an unknown build as unclassified (None), not hg19 PAR."""
    result = raw_parse.is_x_par("X", pos, unknown_build)
    assert result is None


def test_raw_parse_explicit_par_and_non_x_independent_of_build() -> None:
    """Explicit PAR chromosomes stay True and autosomes/Y stay False even with unknown build."""
    assert raw_parse.is_x_par("XY", 150_000, None) is True
    assert raw_parse.is_x_par("25", 150_000, "unknown") is True
    assert raw_parse.is_x_par("PAR1", 150_000, None) is True
    assert raw_parse.is_x_par("1", 150_000, None) is False
    assert raw_parse.is_x_par("Y", 150_000, "unknown") is False


def test_raw_parse_known_builds_use_canonical_x_par_boundaries() -> None:
    """is_x_par distinguishes build-specific boundaries across all four supported builds."""
    # Position 154,700,000 is inside NCBI36 X PAR2 only (below GRCh37/GRCh38/T2T PAR2).
    assert raw_parse.is_x_par("X", 154_700_000, "NCBI36") is True
    assert raw_parse.is_x_par("X", 154_700_000, "hg18") is True
    assert raw_parse.is_x_par("X", 154_700_000, "GRCh37") is False
    assert raw_parse.is_x_par("X", 154_700_000, "GRCh38") is False
    assert raw_parse.is_x_par("X", 154_700_000, "T2T-CHM13v2.0") is False

    # Position 50,000 is inside NCBI36, GRCh38, and T2T PAR1, but pre-PAR1 on GRCh37.
    assert raw_parse.is_x_par("X", 50_000, "NCBI36") is True
    assert raw_parse.is_x_par("X", 50_000, "GRCh37") is False
    assert raw_parse.is_x_par("X", 50_000, "GRCh38") is True
    assert raw_parse.is_x_par("X", 50_000, "t2t") is True


def test_single_authoritative_par_table_consistent_across_all_six_consumers() -> None:
    """All six consumer modules derive PAR boundaries from core.par_regions without drift."""
    from wgsextract_cli.core import par_regions

    expected_builds = {
        "NCBI36": (
            (1, 2_709_520),
            (154_584_238, 154_913_754),
            (1, 2_709_520),
            (57_443_438, 57_772_954),
        ),
        "GRCh37": (
            (60_001, 2_699_520),
            (154_931_044, 155_260_560),
            (10_001, 2_649_520),
            (59_034_050, 59_363_566),
        ),
        "GRCh38": (
            (10_001, 2_781_479),
            (155_701_383, 156_030_895),
            (10_001, 2_781_479),
            (56_887_903, 57_217_415),
        ),
        "T2T-CHM13v2.0": (
            (1, 2_394_410),
            (153_925_835, 154_259_566),
            (1, 2_458_320),
            (62_122_810, 62_460_029),
        ),
    }

    assert set(par_regions.PAR_REGIONS) == set(expected_builds)
    for build, (xp1, xp2, yp1, yp2) in expected_builds.items():
        reg = par_regions.PAR_REGIONS[build]
        assert reg.x_par1 == xp1
        assert reg.x_par2 == xp2
        assert reg.y_par1 == yp1
        assert reg.y_par2 == yp2
        assert reg.source.startswith(("UCSC", "Genome Reference Consortium", "T2T"))
        assert par_regions.is_par_x(xp1[0], build) is True
        assert par_regions.is_par_x(xp1[1], build) is True
        assert par_regions.is_par_x(xp1[1] + 1, build) is False
        assert par_regions.is_par_x(xp2[0] - 1, build) is False
        assert par_regions.is_par_x(xp2[0], build) is True
        assert par_regions.is_par_x(xp2[1], build) is True
        assert par_regions.is_par_y(yp1[0], build) is True
        assert par_regions.is_par_y(yp1[1] + 1, build) is False
        assert par_regions.is_par_y(yp2[0], build) is True

    # Unknown build returns None from helpers.
    assert par_regions.is_par_x(100_000, "unknown") is None
    assert par_regions.is_par_y(100_000, "unknown") is None
    assert par_regions.non_par_x_intervals("unknown") is None
    assert par_regions.non_par_x_intervals("GRCh37") == (
        (1, 60_000),
        (2_699_521, 154_931_043),
        (155_260_561, 155_270_560),
    )
    assert par_regions.non_par_x_intervals("T2T-CHM13v2.0") == (
        (2_394_411, 153_925_834),
    )

    # Consumer 1: core/sample_ploidy.py (no local _CHRX_PAR_INTERVALS table).
    assert not hasattr(sample_ploidy, "_CHRX_PAR_INTERVALS")
    for build in par_regions.ALIGNMENT_PAR_BUILDS:
        reg = par_regions.PAR_REGIONS[build]
        for pos in (reg.x_par1[0], reg.x_par1[1], reg.x_par2[0], reg.x_par2[1]):
            assert (
                sample_ploidy.expected_chrx_ploidy("chrX", pos, reg.x_length, "Male")
                == 2
            )
        assert (
            sample_ploidy.expected_chrx_ploidy(
                "chrX", reg.x_par1[1] + 1, reg.x_length, "Male"
            )
            == 1
        )

    # Consumer 2: core/microarray/raw_parse.py
    assert raw_parse.X_PAR_RANGES == {
        "hg18": par_regions.PAR_REGIONS["NCBI36"].x_pars,
        "hg19": par_regions.PAR_REGIONS["GRCh37"].x_pars,
        "hg38": par_regions.PAR_REGIONS["GRCh38"].x_pars,
        "t2t": par_regions.PAR_REGIONS["T2T-CHM13v2.0"].x_pars,
    }

    # Consumer 3: core/raw/dfasta_info.py (no local _X_PAR_INTERVALS table).
    assert not hasattr(dfasta_info, "_X_PAR_INTERVALS")
    grch38_pars = par_regions.x_par_intervals("hg38")
    assert grch38_pars == par_regions.PAR_REGIONS["GRCh38"].x_pars
    assert dfasta_info._outside_par(1, 3_000_000, grch38_pars) == [
        (0, 10_000),
        (2_781_479, 3_000_000),
    ]

    # Consumer 4: core/microarray/templates.py (no local _X_PARS_GRCH37 table).
    assert not hasattr(templates, "_X_PARS_GRCH37")
    assert (
        templates._haploid_letter("AA", "X", "154657830", True, build="NCBI36") == "AA"
    )
    assert (
        templates._haploid_letter("AA", "X", "154657830", True, build="GRCh37") == "A"
    )

    # Consumer 5: core/sex_inference.py
    for build in par_regions.ALIGNMENT_PAR_BUILDS:
        reg = par_regions.PAR_REGIONS[build]
        assert sex_inference.same_sex_assembly(reg.x_length, reg.y_length) is True
        assert sex_inference.nonpar_bounds("X", reg.x_length) == reg.x_nonpar_0based
        assert sex_inference.nonpar_bounds("Y", reg.y_length) == reg.y_nonpar_0based

    # Consumer 6: core/ref_library/processing.py (derived bcftools templates).
    assert par_regions.bcftools_ploidy_x_haploid_bounds("GRCh37") == (
        60_000,
        2_699_521,
        154_931_043,
    )
    assert par_regions.bcftools_ploidy_x_haploid_bounds("GRCh38") == (
        9_999,
        2_781_480,
        155_701_381,
    )
    assert "chrX 1 60000 M 1" in processing._PLOIDY_TEMPLATES["GRCh37"]
    assert "chrX 2699521 154931043 M 1" in processing._PLOIDY_TEMPLATES["GRCh37"]
    assert "chrX 1 9999 M 1" in processing._PLOIDY_TEMPLATES["GRCh38"]
    assert "chrX 2781480 155701381 M 1" in processing._PLOIDY_TEMPLATES["GRCh38"]
