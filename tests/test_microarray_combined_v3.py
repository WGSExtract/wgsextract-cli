"""Tests for keeping CombinedKit v3 alongside CombinedKit v5."""

import gzip
from collections.abc import Collection
from pathlib import Path

import pytest

from wgsextract_cli.core.microarray.combined_v3 import convert_to_combined_v3
from wgsextract_cli.core.microarray.formats import (
    COMBINED_V3_FORMAT,
    COMBINED_V3_TEMPLATES,
    get_template_format,
    resolve_format_key,
)
from wgsextract_cli.core.microarray.identity import MicroarrayIdentity, load_rsid_map
from wgsextract_cli.core.microarray.targets import lifted_chain
from wgsextract_cli.core.microarray.templates import template_resource_paths
from wgsextract_cli.core.utils import UsageError, WGSExtractError

_HG18_CHAIN = "chain 1000 chr3 2000000 + 999000 1000000 chr3 2000000 + 1000000 1001000 1\n1000\n\n"


def _install_classic_v3_templates(
    root: Path,
    body_overrides: dict[str, str] | None = None,
    *,
    skip: Collection[str] = (),
) -> str:
    """Install minimal valid stubs for all 14 classic CombinedKit v3 templates
    plus a synthetic hg18ToHg19 chain; return the chain path."""
    overrides = body_overrides or {}
    head = root / "microarray/raw_file_templates/head"
    body = root / "microarray/raw_file_templates/body"
    head.mkdir(parents=True, exist_ok=True)
    body.mkdir(parents=True, exist_ok=True)
    for name in COMBINED_V3_TEMPLATES:
        if name in skip:
            continue
        fmt = get_template_format(name)
        assert fmt is not None
        suffix = fmt["suffix"]
        parts = int(fmt.get("parts", 1))
        (head / f"{name}{suffix}").write_text("# header\n", encoding="utf-8")
        content = overrides.get(name, "")
        if parts > 1:
            (body / f"{name}_1{suffix}").write_text(content, encoding="utf-8")
            for idx in range(2, parts + 1):
                (body / f"{name}_{idx}{suffix}").write_text("", encoding="utf-8")
        else:
            (body / f"{name}{suffix}").write_text(content, encoding="utf-8")
    chain = root / "NCBI36_to_GRCh37.chain.gz"
    chain.write_bytes(gzip.compress(_HG18_CHAIN.encode()))
    return str(chain)


def test_combined_v3_filters_combinedkit_v5_to_classic_templates(tmp_path):
    assert resolve_format_key("combined_v3") == COMBINED_V3_FORMAT
    assert resolve_format_key("combined_v5") is None

    chain = _install_classic_v3_templates(
        tmp_path,
        {"23andMe_V3": "rsV3Name\t1\t100\nrsShared\t1\t200\n"},
    )
    body = tmp_path / "microarray/raw_file_templates/body"
    (body / "MyHeritage_V3.csv").write_text("rsV5Only\t1\t300\n", encoding="utf-8")

    kit_v5 = tmp_path / "sample_CombinedKit.txt"
    kit_v5.write_text(
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rsV2Name\t1\t100\tAG\n"
        "rsShared\t1\t200\tCC\n"
        "rsV5Only\t1\t300\tTT\n",
        encoding="utf-8",
    )
    out_v3 = tmp_path / "sample_CombinedKit_v3.txt"
    tally = convert_to_combined_v3(str(kit_v5), str(out_v3), str(tmp_path), chain)

    assert out_v3.read_text(encoding="utf-8").splitlines() == [
        "# rsid\tchromosome\tposition\tgenotype",
        "rsV3Name\t1\t100\tAG",
        "rsShared\t1\t200\tCC",
    ]
    assert (tally.sites, tally.called, tally.het) == (2, 2, 1)
    assert body / "23andMe_V3.txt" in template_resource_paths(
        str(tmp_path), COMBINED_V3_FORMAT
    )

    # CHM13 rejected_ids masks a v3 rsID even when the v5 row was called.
    out_masked = tmp_path / "sample_CombinedKit_v3_masked.txt"
    masked_tally = convert_to_combined_v3(
        str(kit_v5),
        str(out_masked),
        str(tmp_path),
        chain,
        rejected_ids={"rsV3Name"},
    )
    assert out_masked.read_text(encoding="utf-8").splitlines() == [
        "# rsid\tchromosome\tposition\tgenotype",
        "rsV3Name\t1\t100\t--",
        "rsShared\t1\t200\tCC",
    ]
    assert (masked_tally.sites, masked_tally.called, masked_tally.het) == (2, 1, 0)


def test_combined_v3_resolve_rsids_and_offline_chain_lookup(tmp_path):
    # A missing chain returns None (warned) without touching the network.
    assert lifted_chain(str(tmp_path), "NCBI36") is None

    # Find a real retired/withdrawn rsID in the packaged dbSNP map.
    retired = next(
        rsid for rsid, entry in load_rsid_map().items() if entry.current is None
    )
    chain = _install_classic_v3_templates(
        tmp_path,
        {"23andMe_V3": f"{retired}\t1\t100\nrsKept\t1\t200\n"},
    )

    kit_v5 = tmp_path / "sample_CombinedKit.txt"
    kit_v5.write_text(
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rsUnlistedV5\t1\t100\tAG\n"
        "rsKept\t1\t200\tCC\n",
        encoding="utf-8",
    )
    out_v3 = tmp_path / "sample_CombinedKit_v3.txt"
    tally = convert_to_combined_v3(
        str(kit_v5),
        str(out_v3),
        str(tmp_path),
        chain,
        identity=MicroarrayIdentity(resolve_rsids=True),
    )
    assert out_v3.read_text(encoding="utf-8").splitlines() == [
        "# rsid\tchromosome\tposition\tgenotype",
        f"{retired}\t1\t100\t--",
        "rsKept\t1\t200\tCC",
    ]
    assert (tally.sites, tally.called, tally.het) == (2, 1, 0)


def test_format_aliases_and_removed_or_internal_formats_in_v04_templates():
    from wgsextract_cli.core.microarray.templates import (
        _PACKAGED_TEMPLATES,
        template_rows,
    )

    assert resolve_format_key("ancestry_v2") == "Ancestry_V2ab"
    assert resolve_format_key("Ancestry_V2") == "Ancestry_V2ab"
    assert resolve_format_key("23andme_v4") == "23andMe_V4"
    assert resolve_format_key("ftdna_v2") == "FTDNA_V2"

    for rejected in (
        "23andme_v5_2025",
        "ancestry_v2_2021",
        "ancestry_v2_2024",
        "myheritage_gsa_2025",
        "myheritage_gsa_2025_609424",
        "23andMe_V4_v3",
        "FTDNA_V2_v3",
    ):
        with pytest.raises(UsageError):
            resolve_format_key(rejected)

    # Merged 23andMe_V4 (v4a-c) and FTDNA_V2 (v2a-d) expand their frozen v3 deltas.
    v4_merged = sum(
        1
        for _ in template_rows(
            "23andMe_V4", str(_PACKAGED_TEMPLATES / "body/23andMe_V4.txt.gz")
        )
    )
    v4_frozen = sum(
        1
        for _ in template_rows(
            "23andMe_V4_v3",
            str(_PACKAGED_TEMPLATES / "body/23andMe_V4_v3.txt.delta.gz"),
        )
    )
    f2_merged = sum(
        1
        for _ in template_rows(
            "FTDNA_V2", str(_PACKAGED_TEMPLATES / "body/FTDNA_V2.csv.gz")
        )
    )
    f2_frozen = sum(
        1
        for _ in template_rows(
            "FTDNA_V2_v3", str(_PACKAGED_TEMPLATES / "body/FTDNA_V2_v3.csv.delta.gz")
        )
    )
    assert v4_merged > v4_frozen == 601_885
    assert f2_merged > f2_frozen == 720_449


def test_stale_v03_delta_falls_through_to_packaged_templates(tmp_path):
    """An un-upgraded v0.3.0 library whose delta references a dropped base
    falls back cleanly to the CLI's packaged template instead of crashing."""
    from wgsextract_cli.core.microarray.templates import (
        _PACKAGED_TEMPLATES,
        _resolve_templates_for_format,
    )

    body = tmp_path / "microarray/raw_file_templates/body"
    body.mkdir(parents=True)
    with gzip.open(
        body / "Ancestry_V2cd.txt.delta.gz", "wt", encoding="utf-8"
    ) as handle:
        handle.write("#base\tAncestry_V2_2021\n=1\n")

    fmt = get_template_format("Ancestry_V2cd")
    assert fmt is not None
    root, paths = _resolve_templates_for_format(
        [str(tmp_path), str(_PACKAGED_TEMPLATES)], "Ancestry_V2cd", fmt
    )
    assert root == str(_PACKAGED_TEMPLATES)
    assert paths == [str(_PACKAGED_TEMPLATES / "body/Ancestry_V2cd.txt.gz")]


def test_combined_v3_requires_hg18_chain_when_affy_template_present(tmp_path):
    """PR #1490 review: never silently drop FTDNA_V1_Affy markers from CombinedKit v3
    when the Affy template is installed without NCBI36_to_GRCh37.chain.gz."""
    _install_classic_v3_templates(
        tmp_path,
        {"23andMe_V3": "rs1\t1\t100\n", "FTDNA_V1_Affy": '"rs2","1","200"\n'},
    )

    kit_v5 = tmp_path / "sample_CombinedKit.txt"
    kit_v5.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t100\tAA\n", encoding="utf-8"
    )
    out_v3 = tmp_path / "sample_CombinedKit_v3.txt"

    with pytest.raises(WGSExtractError, match="NCBI36_to_GRCh37.chain.gz"):
        convert_to_combined_v3(str(kit_v5), str(out_v3), str(tmp_path), lift_chain=None)
    assert not out_v3.exists()


def test_combined_v3_rejects_incomplete_template_installation(tmp_path):
    """PR #1490 review: fail loudly instead of publishing a partial CombinedKit v3
    when any classic template is missing from the installation."""
    chain = _install_classic_v3_templates(
        tmp_path,
        {"23andMe_V3": "rs1\t1\t100\n"},
        skip={"LDNA_V2"},
    )
    kit_v5 = tmp_path / "sample_CombinedKit.txt"
    kit_v5.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t100\tAA\n", encoding="utf-8"
    )
    out_v3 = tmp_path / "sample_CombinedKit_v3.txt"

    with pytest.raises(WGSExtractError, match=r"LDNA_V2.*data get bootstrap"):
        convert_to_combined_v3(str(kit_v5), str(out_v3), str(tmp_path), chain)
    assert not out_v3.exists()


def test_sort_within_chromosomes_orders_coordinates_and_preserves_ties():
    """_sort_within_chromosomes() yields coordinate-sorted rows within each
    chromosome while preserving chromosome order and relative order of ties."""
    from wgsextract_cli.core.microarray.templates import _sort_within_chromosomes

    unsorted = [
        ("rs_a", "1", "200"),
        ("rs_b", "1", "100"),
        ("rs_x1", "X", "10000"),
        ("rs_x2", "X", "2000"),
        ("rs_mt1", "MT", "10007"),
        ("rs_mt2", "MT", "1002"),
        ("rs_mt3", "MT", "10007"),
        ("rs_mt4", "MT", "10"),
    ]
    assert list(_sort_within_chromosomes(unsorted)) == [
        ("rs_b", "1", "100"),
        ("rs_a", "1", "200"),
        ("rs_x2", "X", "2000"),
        ("rs_x1", "X", "10000"),
        ("rs_mt4", "MT", "10"),
        ("rs_mt2", "MT", "1002"),
        ("rs_mt1", "MT", "10007"),
        ("rs_mt3", "MT", "10007"),
    ]


def test_packaged_templates_are_coordinate_sorted_within_chromosomes():
    """Every packaged template body (including deltas) is coordinate-sorted
    within each chromosome."""
    from wgsextract_cli.core.microarray.templates import _PACKAGED_TEMPLATES, _body_rows

    for path in sorted((_PACKAGED_TEMPLATES / "body").iterdir()):
        if not path.is_file():
            continue
        fmt = path.name.split(".")[0]
        prev_chr = None
        prev_pos = -1
        for _, chrom, pos_s in _body_rows(fmt, str(path), stream=True):
            if not pos_s.isdigit():
                continue
            pos = int(pos_s)
            if chrom != prev_chr:
                prev_chr = chrom
                prev_pos = pos
            else:
                assert pos >= prev_pos, (
                    f"{path.name} has out-of-order position on {chrom}: {pos} < {prev_pos}"
                )
                prev_pos = pos
