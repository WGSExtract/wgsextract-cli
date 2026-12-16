"""Regression tests for consolidated pseudoautosomal (PAR1/PAR2) boundaries (#2756)."""

from __future__ import annotations

from pathlib import Path

import pytest

from wgsextract_cli.core import sample_ploidy, sex_inference
from wgsextract_cli.core.microarray import raw_compare, raw_info, raw_parse, templates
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


def _write_minimal_vendor_template(
    tmp_path: Path,
    format_name: str,
    markers: tuple[tuple[str, int, str], ...],
) -> tuple[Path, Path]:
    """Create a minimal male kit and vendor template for ``format_name``."""
    tmpl_root = tmp_path / "raw_file_templates"
    (tmpl_root / "head").mkdir(parents=True, exist_ok=True)
    (tmpl_root / "body").mkdir(exist_ok=True)
    (tmpl_root / "head" / f"{format_name}.txt").write_text(
        "# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8"
    )

    body_lines: list[str] = []
    kit_lines: list[str] = ["# rsid\tchromosome\tposition\tgenotype\n"]
    for i in range(120):
        rsid = f"rs_nonpar_{i}"
        pos = 10_000_000 + i * 1_000
        body_lines.append(f"{rsid}\tX\t{pos}\n")
        kit_lines.append(f"{rsid}\tX\t{pos}\tAA\n")
    for rsid, pos, gt in markers:
        body_lines.append(f"{rsid}\tX\t{pos}\n")
        kit_lines.append(f"{rsid}\tX\t{pos}\t{gt}\n")

    (tmpl_root / "body" / f"{format_name}.txt").write_text(
        "".join(body_lines), encoding="utf-8"
    )
    kit_path = tmp_path / f"male_kit_{format_name}.txt"
    kit_path.write_text("".join(kit_lines), encoding="utf-8")
    out_path = tmp_path / f"out_{format_name}.txt"
    return kit_path, out_path


def _parse_emitted_genotypes(path: Path) -> dict[str, str]:
    emitted: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or not line.strip():
            continue
        rsid, _chrom, _pos_str, gt = line.split("\t")
        emitted[rsid] = gt
    return emitted


def test_23andme_v2_packaged_body_contains_ncbi36_par2_markers() -> None:
    """Confirm the four NCBI36-only PAR2 markers exist in the shipped 23andMe_V2 body."""
    fmt = templates.get_template_format("23andMe_V2")
    assert fmt is not None
    assert fmt.get("build") == "NCBI36"
    body = _PACKAGED_TEMPLATES / "body" / "23andMe_V2.txt.gz"
    wanted = {rsid for rsid, _, _ in _V2_NCBI36_ONLY_PAR2_MARKERS}
    found: dict[str, tuple[str, int]] = {}
    for rsid, chrom, pos in templates.template_rows("23andMe_V2", str(body)):
        if rsid in wanted:
            found[rsid] = (chrom, int(pos))
    assert found == {rsid: ("X", pos) for rsid, pos, _ in _V2_NCBI36_ONLY_PAR2_MARKERS}


def test_23andme_v2_male_ncbi36_par2_markers_are_written_diploid(
    tmp_path: Path,
) -> None:
    """Male 23andMe V2 export must write all 4 NCBI36 PAR2 markers as diploid (2 letters)."""
    kit_path, out_path = _write_minimal_vendor_template(
        tmp_path, "23andMe_V2", _V2_NCBI36_ONLY_PAR2_MARKERS
    )

    # Without a lift chain, convert_to_vendor_format matches markers by rsID
    # and writes them at the template's NCBI36 coordinates.
    templates.convert_to_vendor_format(
        "23andMe_V2", str(kit_path), str(out_path), str(tmp_path)
    )
    emitted = _parse_emitted_genotypes(out_path)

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


def test_headerless_unrecognized_kit_does_not_classify_x_par_or_default_x_ploidy(
    tmp_path: Path,
) -> None:
    """Headerless unrecognized kits (assumed build) must not assign GRCh37 PAR or default X ploidy 2.0."""
    lines = ["rs_unknown_par\tX\t150000\tAG"]
    for i in range(60):
        gt = "AG" if i % 3 == 0 else "AA"
        lines.append(f"rs_unknown_x_{i}\tX\t{5_000_000 + i * 100}\t{gt}")
    lines.append("rs_unknown_a1\t1\t100000\tCC")
    content = "\n".join(lines) + "\n"

    kit1 = tmp_path / "headerless_1.txt"
    kit2 = tmp_path / "headerless_2.txt"
    kit1.write_text(content, encoding="utf-8")
    kit2.write_text(content, encoding="utf-8")

    # Public raw_info path: X has only unclassified calls -> inferred_sex is None
    # and X ploidy is None (NOT defaulted to 2.0), while autosome chr1 stays 2.0.
    info = raw_info.analyze_raw_file(kit1)
    assert info.build_source.startswith("assumed default")
    assert info.inferred_sex is None
    by_seq = {seq.name: seq for seq in info.sequences}
    assert by_seq["X"].ploidy is None
    assert by_seq["1"].ploidy == 2.0

    # Public raw_compare path: X:150000 must NOT be lumped into PAR ("XY").
    comparison = raw_compare.compare_raw_files(kit1, kit2)
    assert comparison.file1.par_probes == 0
    assert comparison.file1.par_encoding == "none"
    assert comparison.file1.inferred_sex is None
    assert comparison.file2.par_probes == 0
    assert comparison.file2.par_encoding == "none"
    assert comparison.file2.inferred_sex is None
    compared_chroms = {row.chrom for row in comparison.chromosomes}
    assert "XY" not in compared_chroms
    assert "X" in compared_chroms


def test_single_authoritative_par_table_consistent_across_all_six_consumers(
    tmp_path: Path,
) -> None:
    """All six consumer modules behave consistently with core.par_regions without drift."""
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

    # Consumer 1: core/sample_ploidy.py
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
        split = sample_ploidy.split_chrx_interval_by_par(
            "chrX", reg.x_par1[1] - 5, reg.x_par1[1] + 5, reg.x_length
        )
        assert split == [
            (reg.x_par1[1] - 5, reg.x_par1[1], False),
            (reg.x_par1[1] + 1, reg.x_par1[1] + 5, True),
        ]

    # Consumer 2: core/microarray/raw_parse.py
    assert raw_parse.X_PAR_RANGES == {
        "hg18": par_regions.PAR_REGIONS["NCBI36"].x_pars,
        "hg19": par_regions.PAR_REGIONS["GRCh37"].x_pars,
        "hg38": par_regions.PAR_REGIONS["GRCh38"].x_pars,
        "t2t": par_regions.PAR_REGIONS["T2T-CHM13v2.0"].x_pars,
    }

    # Consumer 3: core/raw/dfasta_info.py — full public analyze_dfasta_file path
    # selects canonical build-specific PAR boundaries itself.
    # Slice chrX:2700000-2700099 lies inside GRCh38 PAR1 (<= 2,781,479) but
    # outside GRCh37 PAR1 (> 2,699,520).
    grch38_par1_dfna = tmp_path / "grch38_par1.dfna"
    grch38_par1_dfna.write_text(
        ">chrX:2700000-2700099 [LN=100] [reference=GRCh38]\n" + ("R" * 100) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    grch37_nonpar_dfna = tmp_path / "grch37_nonpar.dfna"
    grch37_nonpar_dfna.write_text(
        ">chrX:2700000-2700099 [LN=100] [reference=GRCh37]\n" + ("R" * 100) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    assert (
        dfasta_info.analyze_dfasta_file(grch38_par1_dfna, detailed=True).inferred_sex
        is None
    )
    assert (
        dfasta_info.analyze_dfasta_file(grch37_nonpar_dfna, detailed=True).inferred_sex
        == "Female (XX)"
    )

    # Straddling GRCh38's exact PAR1 boundary (2,781,479 | 2,781,480): het calls
    # strictly inside PAR1 with homozygous non-PAR and called chrY infer Male (XY).
    grch38_border_dfna = tmp_path / "grch38_border.dfna"
    grch38_border_dfna.write_text(
        ">chrX:2781380-2781579 [LN=200] [reference=GRCh38]\n"
        + ("R" * 100)
        + ("A" * 100)
        + "\n"
        + ">chrY:1000000-1000099 [LN=100]\n"
        + ("A" * 100)
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    assert (
        dfasta_info.analyze_dfasta_file(grch38_border_dfna, detailed=True).inferred_sex
        == "Male (XY)"
    )

    # Consumer 4: core/microarray/templates.py — public convert_to_vendor_format
    # uses NCBI36 PAR2 for 23andMe_V2 (diploid) and GRCh37 non-PAR for 23andMe_V3 (haploid).
    probe = (("rs17653586", 154_657_830, "AA"),)
    v2_kit, v2_out = _write_minimal_vendor_template(
        tmp_path / "v2", "23andMe_V2", probe
    )
    v3_kit, v3_out = _write_minimal_vendor_template(
        tmp_path / "v3", "23andMe_V3", probe
    )
    templates.convert_to_vendor_format(
        "23andMe_V2", str(v2_kit), str(v2_out), str(tmp_path / "v2")
    )
    templates.convert_to_vendor_format(
        "23andMe_V3", str(v3_kit), str(v3_out), str(tmp_path / "v3")
    )
    assert _parse_emitted_genotypes(v2_out)["rs17653586"] == "AA"
    assert _parse_emitted_genotypes(v3_out)["rs17653586"] == "A"

    # Consumer 5: core/sex_inference.py
    for build in par_regions.ALIGNMENT_PAR_BUILDS:
        reg = par_regions.PAR_REGIONS[build]
        assert sex_inference.same_sex_assembly(reg.x_length, reg.y_length) is True
        assert sex_inference.nonpar_bounds("X", reg.x_length) == reg.x_nonpar_0based
        assert sex_inference.nonpar_bounds("Y", reg.y_length) == reg.y_nonpar_0based

    # Consumer 6: core/ref_library/processing.py — public install_ploidy_files
    # emits rules matching par_regions.bcftools_ploidy_x_haploid_bounds.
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
    ploidy_dir = tmp_path / "ploidy_ref"
    ploidy_dir.mkdir()
    assert processing.install_ploidy_files(str(ploidy_dir)) is True
    hg19_rules = {
        tuple(line.split())
        for line in (ploidy_dir / "ploidy_hg19.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    }
    hg38_rules = {
        tuple(line.split())
        for line in (ploidy_dir / "ploidy_hg38.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    }
    assert ("chrX", "1", "60000", "M", "1") in hg19_rules
    assert ("chrX", "2699521", "154931043", "M", "1") in hg19_rules
    assert ("chrX", "1", "9999", "M", "1") in hg38_rules
    assert ("chrX", "2781480", "155701381", "M", "1") in hg38_rules
