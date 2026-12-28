"""Offline synthetic tests for TheYtree Y-DNA & mtDNA converters, custom MT trees, and links."""

from __future__ import annotations

import json
import os
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from scripts.build_theytree_tree import (
    ROOT_KEY,
    _read_chr_y_fasta,
    build_mt_tree,
    build_y_tree,
    normalize_mt_mutation,
)
from scripts.build_theytree_tree import (
    main as build_theytree_main,
)
from wgsextract_cli.api.lineage import LineageMtParams
from wgsextract_cli.core import haplogrep_trees
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.issue_report.redaction import _PUBLIC_HOSTS, Redactor
from wgsextract_cli.core.lineage_links import link_target, tree_links_for
from wgsextract_cli.core.ref_library.needs import haplogrep_need
from wgsextract_cli.core.result_card import render_card
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.server import analysis_downloads, preflight_analysis_data
from wgsextract_cli.ydna.yleaf_native.custom_trees import file_tree as y_file_tree
from wgsextract_cli.ydna.yleaf_native.tree import Tree


def _synthetic_y_snapshot() -> tuple[list[dict], list[dict]]:
    nodes = [
        {"name": "ROOT", "parent_name": ""},
        {"name": "Denisovans", "parent_name": "ROOT"},
        {"name": "Neanderthals_And_Modern_Humans", "parent_name": "ROOT"},
        {"name": "Modern_Humans", "parent_name": "Neanderthals_And_Modern_Humans"},
        {"name": "A0-T", "parent_name": "Modern_Humans"},
        {"name": "O", "parent_name": "A0-T"},
        {"name": "O*", "parent_name": "O"},
        {"name": "O-M122", "parent_name": "O"},
        {"name": "O-MF12414", "parent_name": "O-M122", "is_mf": 1},
        {"name": "O-F15365", "parent_name": "O-MF12414"},
        {"name": "R-M343", "parent_name": "A0-T"},
        {"name": "J-L255", "parent_name": "A0-T"},
    ]
    mutations = [
        # Confirmed T2T-only marker on O (C->T transition, excluded from _ancient)
        {
            "snpname": "TY289101",
            "haplogroup": "O",
            "location": 0,
            "hg19": 0,
            "CP0865692": 10,
            "ref": "C",
            "alt": "T",
            "badregion": 0,
            "under_observation": 0,
        },
        # Confirmed multi-build marker on O-M122 (A->G, kept in _ancient)
        {
            "snpname": "M122/TYT194928",
            "haplogroup": "O-M122",
            "location": 20,
            "hg19": 20,
            "CP0865692": 20,
            "ref": "A",
            "alt": "G",
            "badregion": 0,
            "under_observation": 0,
        },
        # Confirmed marker on O-F15365 (T->C)
        {
            "snpname": "F15365",
            "haplogroup": "O-F15365",
            "location": 30,
            "hg19": 30,
            "CP0865692": 30,
            "ref": "T",
            "alt": "C",
            "badregion": 0,
            "under_observation": 0,
        },
        # R-M343 reference-lineage marker (anc=C, der=A; hg38 FASTA is A)
        {
            "snpname": "PF6242/M343",
            "haplogroup": "R-M343",
            "location": 40,
            "hg19": 40,
            "CP0865692": 40,
            "ref": "C",
            "alt": "A",
            "badregion": 0,
            "under_observation": 0,
        },
        # Inversion-strand marker on O-M122 in T2T (anc=C, der=A; T2T FASTA has complement G)
        {
            "snpname": "INV1",
            "haplogroup": "O-M122",
            "location": 50,
            "hg19": 50,
            "CP0865692": 50,
            "ref": "C",
            "alt": "A",
            "badregion": 0,
            "under_observation": 0,
        },
        # Conflicting polarity marker on J-L255 (anc=G, der=T; hg38 FASTA has T off-path)
        {
            "snpname": "CONFLICT1",
            "haplogroup": "J-L255",
            "location": 60,
            "hg19": 60,
            "CP0865692": 60,
            "ref": "G",
            "alt": "T",
            "badregion": 0,
            "under_observation": 0,
        },
        # Under-observation marker
        {
            "snpname": "OBS1",
            "haplogroup": "O",
            "location": 70,
            "hg19": 70,
            "CP0865692": 70,
            "ref": "A",
            "alt": "C",
            "badregion": 0,
            "under_observation": 1,
        },
        # Badregion marker
        {
            "snpname": "BAD1",
            "haplogroup": "O",
            "location": 80,
            "hg19": 80,
            "CP0865692": 80,
            "ref": "A",
            "alt": "C",
            "badregion": 1,
            "under_observation": 0,
        },
        # Indel (should always be skipped for Yleaf SNV tables)
        {
            "snpname": "INDEL1",
            "haplogroup": "O",
            "location": 90,
            "hg19": 90,
            "CP0865692": 90,
            "ref": "AT",
            "alt": "A",
            "mutation_type": "DEL",
        },
    ]
    return nodes, mutations


def test_2772_build_y_tree_filters_mf_archaic_and_verifies_fasta_polarity(
    tmp_path: Path,
) -> None:
    nodes, mutations = _synthetic_y_snapshot()

    # Synthetic hg38 FASTA (R-M343 derived at 40=A; off-path 20=A, 30=T, 50=C; conflict 60=T)
    hg38_seq = ["N"] * 100
    hg38_seq[19] = "A"
    hg38_seq[29] = "T"
    hg38_seq[39] = "A"
    hg38_seq[49] = "C"
    hg38_seq[59] = "T"
    hg38_fa = tmp_path / "hg38.fa"
    hg38_fa.write_text(">chrY\n" + "".join(hg38_seq) + "\n", encoding="utf-8")

    # Synthetic T2T FASTA (J-L255 derived at 60=T; O-M122 pos 50 inverted so base is G=comp(C))
    t2t_seq = ["N"] * 100
    t2t_seq[9] = "C"
    t2t_seq[19] = "A"
    t2t_seq[29] = "T"
    t2t_seq[39] = "C"
    t2t_seq[49] = "G"
    t2t_seq[59] = "T"
    t2t_fa = tmp_path / "t2t.fa"
    t2t_fa.write_text(">CP086569.2\n" + "".join(t2t_seq) + "\n", encoding="utf-8")

    out_dir = tmp_path / "theytree_y"
    audit = build_y_tree(
        nodes,
        mutations,
        out_dir,
        exclude_mf=True,
        prune_archaic=True,
        fastas={"hg38": hg38_fa, "t2t": t2t_fa},
    )

    tree_data = json.loads((out_dir / "tree.json").read_text(encoding="utf-8"))
    assert ROOT_KEY in tree_data
    assert "Denisovans" not in tree_data
    assert "Neanderthals_And_Modern_Humans" not in tree_data
    assert "O*" not in tree_data
    assert "O-MF12414" not in tree_data
    assert "O-F15365" in tree_data["O-M122"]
    assert audit["dropped_paragroups"] == 1

    # Native Yleaf Tree & custom_trees.file_tree both accept the generated output.
    parsed = Tree(out_dir / "tree.json")
    assert parsed.get("O-F15365") is not None
    loaded = y_file_tree(
        out_dir / "tree.json", out_dir / "positions" / "t2t.txt", "t2t"
    )
    assert loaded.tree_file == (out_dir / "tree.json").resolve()

    # Check hg38 FASTA audit dropped conflict at 60 and kept M343 at 40.
    hg38_audit = audit["builds"]["hg38"]["fasta_audit"]
    assert hg38_audit["verified_exact"] == 4
    assert hg38_audit["polarity_conflict_dropped"] == 1

    # Check T2T FASTA audit complemented inversion at 50 (C->A became G->T).
    t2t_audit = audit["builds"]["t2t"]["fasta_audit"]
    assert t2t_audit["inversion_complemented"] == 1
    t2t_rows = (
        (out_dir / "positions" / "t2t.txt").read_text(encoding="utf-8").splitlines()
    )
    inv_rows = [r for r in t2t_rows if r.startswith("chrY\tINV1\t")]
    assert inv_rows == ["chrY\tINV1\tO-M122\t50\tG->T\tG\tT"]

    # Ancient table drops C->T (TY289101 at pos 10).
    ancient_text = (out_dir / "positions" / "t2t_ancient.txt").read_text(
        encoding="utf-8"
    )
    assert "TY289101" not in ancient_text
    assert "M122" in ancient_text


def _synthetic_mt_snapshot() -> dict:
    return {
        "version": "2026.01",
        "coordinate_reference": "mt-MRCA",
        "rcrs_node": "H2a2a1",
        "tree": {
            "name": "mt-MRCA",
            "mutations": [],
            "children": [
                {
                    "name": "L0",
                    "mutations": [
                        {"pos": 152, "ref": "T", "alt": "C", "notation": "T152C"},
                        "8281-8283d",
                    ],
                    "children": [],
                },
                {
                    "name": "H2a2a",
                    "mutations": [{"pos": 263, "ref": "A", "alt": "G"}],
                    "children": [
                        {
                            "name": "H2a2a1",
                            "mutations": [{"pos": 750, "ref": "G", "alt": "A"}],
                            "children": [],
                        },
                        {
                            "name": "B4a",
                            "mutations": [
                                {"pos": 400, "ref": "C", "alt": "T"},
                                "309.1C",
                                "152C!",
                            ],
                            "children": [],
                        },
                    ],
                },
            ],
        },
    }


def test_mt_bundle_override_drops_indexes_from_support_and_previous_build(
    tmp_path: Path,
) -> None:
    support = tmp_path / "support"
    support.mkdir()
    (support / "rcrs.fasta").write_text(">old\nACGT\n", encoding="ascii")
    indexes = ("rcrs.fasta.fai", "rcrs.dict")
    for name in indexes:
        (support / name).write_text("old\n", encoding="ascii")
    bundle = tmp_path / "bundle"
    build_mt_tree(_synthetic_mt_snapshot(), bundle, support_dir=support)
    assert all((bundle / name).is_file() for name in indexes)
    replacement = tmp_path / "replacement.fa"
    replacement.write_text(">new\nAC\nGT\n", encoding="ascii")
    audit = build_mt_tree(
        _synthetic_mt_snapshot(), bundle, support_dir=support, rcrs_fasta=replacement
    )
    assert (bundle / "rcrs.fasta").read_bytes() == replacement.read_bytes()
    assert not any((bundle / name).exists() for name in indexes)
    assert not set(indexes).intersection(audit["support_files"])


def test_2772_build_mt_tree_reroots_to_rcrs_and_validates_custom_mt_config(
    tmp_path: Path,
) -> None:
    rcrs_fasta = tmp_path / "rcrs.fasta"
    rcrs_fasta.write_text(">chrM\n" + ("A" * 16569) + "\n", encoding="utf-8")

    out_dir = tmp_path / "theytree_mt"
    audit = build_mt_tree(
        _synthetic_mt_snapshot(),
        out_dir,
        tree_id="theytree-rcrs",
        name="TheYtree MT Tree",
        rcrs_fasta=rcrs_fasta,
    )

    assert audit["rerooted_to_rcrs"] is True
    assert audit["xml_root"] == "H2a2a1"

    xml_root = ET.fromstring((out_dir / "tree.xml").read_text(encoding="utf-8"))
    top = xml_root.find("haplogroup")
    assert top is not None and top.attrib["name"] == "H2a2a1"
    # Root H2a2a1 has 0 polys relative to rCRS.
    assert [p.text for p in top.findall("./details/poly")] == []

    # Reversed edge H2a2a1 -> H2a2a inverts G750A to 750G.
    h2a2a = top.find("./haplogroup[@name='H2a2a']")
    assert h2a2a is not None
    assert [p.text for p in h2a2a.findall("./details/poly")] == ["750G"]

    # Reversed edge H2a2a -> mt-MRCA inverts A263G to 263A.
    mrca = h2a2a.find("./haplogroup[@name='mt-MRCA']")
    assert mrca is not None
    assert [p.text for p in mrca.findall("./details/poly")] == ["263A"]

    # Off-spine L0 expands deletion range 8281-8283d.
    l0 = mrca.find("./haplogroup[@name='L0']")
    assert l0 is not None
    assert [p.text for p in l0.findall("./details/poly")] == [
        "152C",
        "8281d",
        "8282d",
        "8283d",
    ]

    # Weights file exists with 6 tab-separated columns.
    weight_lines = (out_dir / "weights.txt").read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("750G\t1.0\t") for line in weight_lines)

    # Custom --tree-file loader accepts tree.yaml or directory.
    loaded_file = haplogrep_trees.file_tree(out_dir / "tree.yaml")
    loaded_dir = haplogrep_trees.file_tree(out_dir)
    assert loaded_file == loaded_dir
    assert loaded_file.spec == "theytree-rcrs@2026.01"

    # [mt_trees.theytree] in config.toml resolves cleanly without network downloads.
    get_config_path().write_text(
        'haplogrep_tree = "theytree"\n\n'
        "[mt_trees.theytree]\n"
        f"tree = {json.dumps(str(out_dir / 'tree.yaml'))}\n",
        encoding="utf-8",
    )
    reload_settings()
    assert "theytree" in haplogrep_trees.available_tree_ids()
    resolved = haplogrep_trees.ensure_tree("theytree")
    assert resolved.id == "theytree"
    assert resolved.spec == "theytree-rcrs@2026.01"
    assert haplogrep_trees.configured_tree_spec().startswith("theytree-rcrs@2026.01")

    # Preflight, ref-needs, and analysis_downloads treat custom MT trees as local-only
    # (never requesting a download for the custom tree; --tree-file requests none at all).
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    params = LineageMtParams(input=vcf, tree="theytree")
    missing_for_custom = preflight_analysis_data.missing_analysis_data(params, None)
    assert all("theytree" not in asset.label.lower() for asset in missing_for_custom)

    file_params = LineageMtParams(input=vcf, tree_file=out_dir / "tree.yaml")
    assert preflight_analysis_data.missing_analysis_data(file_params, None) == []
    assert analysis_downloads.analysis_licences(file_params) == []
    assert analysis_downloads.analysis_transfer_size(file_params, [], {}) is None
    assert (
        haplogrep_need(
            "lineage mt",
            type(
                "Args",
                (),
                {
                    "tree": None,
                    "tree_file": out_dir / "tree.yaml",
                    "ref": None,
                    "download": False,
                },
            )(),
        )
        == []
    )


def test_2772_custom_mt_tree_rejects_builtin_override_and_missing_files(
    tmp_path: Path,
) -> None:
    get_config_path().write_text(
        '[mt_trees.phylotree-fu-rcrs]\ntree = "x/tree.yaml"\n',
        encoding="utf-8",
    )
    reload_settings()
    with pytest.raises(WGSExtractError, match="cannot override built-in"):
        haplogrep_trees.configured_mt_trees()

    bad_yaml = tmp_path / "tree.yaml"
    bad_yaml.write_text(
        "id: broken\nversion: 1.0\ntree: missing.xml\nweights: w.txt\nfasta: r.fa\n",
        encoding="utf-8",
    )
    with pytest.raises(WGSExtractError, match="missing tree file"):
        haplogrep_trees.file_tree(bad_yaml)


def test_2772_normalize_mt_mutation_handles_variants() -> None:
    assert [m.notation for m in normalize_mt_mutation("T152C")] == ["152C"]
    assert [m.notation for m in normalize_mt_mutation("249d")] == ["249d"]
    assert [m.notation for m in normalize_mt_mutation("309.1C")] == ["309.1C"]
    assert [m.notation for m in normalize_mt_mutation("152C!")] == ["152C!"]
    assert [m.notation for m in normalize_mt_mutation("8281-8283d")] == [
        "8281d",
        "8282d",
        "8283d",
    ]


@pytest.mark.parametrize("alt", [None, "AN", "D", "-"])
def test_structured_insertions_require_inserted_bases(alt: str | None) -> None:
    with pytest.raises(ValueError, match="insertion"):
        normalize_mt_mutation({"pos": 5, "type": "INS", "alt": alt})


def test_reversed_mt_deletion_is_not_an_empty_mutation() -> None:
    with pytest.raises(ValueError, match="8283-8281d"):
        normalize_mt_mutation("8283-8281d")


def test_2772_theytree_outbound_links_and_result_card() -> None:
    assert link_target("O-M122*(xO-F36)", marker="M122", tree_id="theytree") == "O-M122"
    assert link_target("O", marker="M175", tree_id="theytree") == "O"
    assert link_target("R-M269", marker="M269", tree_id="yfull") == "R-M269"

    assert tree_links_for("theytree", "O-M122") == [
        ("TheYtree", "https://www.theytree.com/tree/O-M122")
    ]
    assert tree_links_for("theytree-rcrs", "B4a", mitochondrial=True) == [
        ("TheYtree mtDNA", "https://www.theytree.com/en/mtintro/B4a")
    ]
    assert "www.theytree.com" not in _PUBLIC_HOSTS
    redacted = Redactor().text("TheYtree: https://www.theytree.com/tree/O-M122")
    assert "O-M122" not in redacted

    result = CommandResult(command="lineage y", status="ok")
    result.set_details(
        {
            "tree_calls": [
                {
                    "id": "theytree",
                    "name": "TheYtree",
                    "version": "2026.01",
                    "haplogroup": "O-M122*(xO-F36)",
                    "haplogroup_marker": "M122",
                    "qc_score": "1.0",
                }
            ]
        }
    )
    html = render_card(result)
    assert 'href="https://www.theytree.com/tree/O-M122"' in html
    assert 'rel="noopener noreferrer"' in html


def test_2772_haplogrep3_smoke_classifies_converted_mt_tree(tmp_path: Path) -> None:
    jar = Path(__file__).resolve().parents[1] / ".pixi/envs/default/bin/haplogrep3.jar"
    java = Path(__file__).resolve().parents[1] / ".pixi/envs/default/lib/jvm/bin/java"
    # Also check main repo checkout when running from a worktree under tmp/.
    if not jar.is_file():
        main_root = Path(__file__).resolve().parents[3]
        jar = main_root / ".pixi/envs/default/bin/haplogrep3.jar"
        java = main_root / ".pixi/envs/default/lib/jvm/bin/java"
    if not jar.is_file() or not java.is_file():
        pytest.skip("haplogrep3.jar or bundled java not available")

    mito = ["A"] * 16569
    mito[262] = "G"  # rCRS at 263
    mito[749] = "A"  # rCRS at 750
    mito[399] = "C"  # rCRS at 400
    rcrs_fa = tmp_path / "rcrs.fasta"
    rcrs_fa.write_text(">chrM\n" + "".join(mito) + "\n", encoding="utf-8")

    payload = {
        "version": "2026.01",
        "coordinate_reference": "mt-MRCA",
        "rcrs_node": "H2a2a1",
        "tree": {
            "name": "mt-MRCA",
            "mutations": [],
            "children": [
                {
                    "name": "H2a2a",
                    "mutations": [{"pos": 263, "ref": "A", "alt": "G"}],
                    "children": [
                        {
                            "name": "H2a2a1",
                            "mutations": [{"pos": 750, "ref": "G", "alt": "A"}],
                            "children": [],
                        },
                        {
                            "name": "B4a",
                            "mutations": [{"pos": 400, "ref": "C", "alt": "T"}],
                            "children": [],
                        },
                    ],
                }
            ],
        },
    }
    tree_dir = tmp_path / "mt_pack"
    build_mt_tree(payload, tree_dir, rcrs_fasta=rcrs_fa)
    (tree_dir / "mtdna.gff").write_text("", encoding="utf-8")
    (tree_dir / "mtdna.aac.txt").write_text("", encoding="utf-8")

    tree = haplogrep_trees.file_tree(tree_dir / "tree.yaml")
    work = tmp_path / "run"
    work.mkdir()
    haplogrep_trees.write_config(tree, work)

    # Sample carrying 750G + 400T relative to rCRS -> B4a!
    vcf = work / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chrM\t400\t.\tC\tT\t50\tPASS\t.\tGT\t1\n"
        "chrM\t750\t.\tA\tG\t50\tPASS\t.\tGT\t1\n",
        encoding="utf-8",
    )
    out = work / "out.txt"
    env = {**os.environ, "PATH": f"{java.parent}:{os.environ.get('PATH', '')}"}
    proc = subprocess.run(
        [
            str(java),
            "-jar",
            str(jar),
            "classify",
            "--tree",
            tree.spec,
            "--in",
            str(vcf),
            "--out",
            str(out),
        ],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    rows = out.read_text(encoding="utf-8").splitlines()
    assert len(rows) >= 2
    assert "\tB4a\t" in rows[1] or '"B4a"' in rows[1]


def test_2772_native_yleaf_analyzes_converted_theytree_y_snapshot(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.ydna.yleaf_native.analysis import analyze

    nodes, mutations = _synthetic_y_snapshot()
    out_dir = tmp_path / "theytree_y"
    build_y_tree(nodes, mutations, out_dir, exclude_mf=True, prune_archaic=True)
    loaded = y_file_tree(
        out_dir / "tree.json", out_dir / "positions" / "t2t.txt", "t2t"
    )

    # Synthetic VCF derived along O -> O-M122 -> O-F15365 (pos 10=T, 20=G, 30=C)
    # and ancestral on R-M343 (40=C) and J-L255 (60=G).
    vcf = tmp_path / "sample_y.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chrY,length=62460029>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Read Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chrY\t10\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t1:20:40\n"
        "chrY\t20\t.\tA\tG\t50\tPASS\t.\tGT:DP:GQ\t1:20:40\n"
        "chrY\t30\t.\tT\tC\t50\tPASS\t.\tGT:DP:GQ\t1:20:40\n"
        "chrY\t40\t.\tC\tA\t50\tPASS\t.\tGT:DP:GQ\t0:20:40\n"
        "chrY\t60\t.\tG\tT\t50\tPASS\t.\tGT:DP:GQ\t0:20:40\n",
        encoding="utf-8",
    )
    run_out = tmp_path / "yleaf_run"
    prediction = analyze(
        vcf,
        run_out,
        build="t2t",
        tree=loaded,
        no_ref_inference=True,
    )
    lines = prediction.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 2
    assert "\tO-F15365\t" in lines[1]


def test_y_fasta_requires_a_unique_target_in_an_assembly(tmp_path: Path) -> None:
    multi_fa = tmp_path / "autosomes.fa"
    multi_fa.write_text(">chr1\nACGT\n>NC_060948.1 Y\nTT\nGG\n", encoding="utf-8")
    assert _read_chr_y_fasta(multi_fa) == "TTGG"
    multi_fa.write_text(">chr1\nACGT\n>chr2\nTTTTGGGG\n", encoding="utf-8")
    with pytest.raises(ValueError, match="No Y"):
        _read_chr_y_fasta(multi_fa)
    multi_fa.write_text(">chrY\nA\n>CP086569.2\nG\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Multiple Y"):
        _read_chr_y_fasta(multi_fa)
    multi_fa.write_text(">custom\nGGTC\n", encoding="utf-8")
    assert _read_chr_y_fasta(multi_fa) == "GGTC"


def test_2772_review_regressions_converter_and_custom_mt_trees(tmp_path: Path) -> None:
    # 2. Disconnected cycles rejected in both Y-DNA and mtDNA trees.
    cyclic_y = [
        {"name": "ROOT", "parent_name": ""},
        {"name": "A", "parent_name": "B"},
        {"name": "B", "parent_name": "A"},
    ]
    with pytest.raises(ValueError, match="Disconnected cycle"):
        build_y_tree(cyclic_y, [], tmp_path / "cyc_y")

    cyclic_mt = {
        "version": "1.0",
        "coordinate_reference": "rCRS",
        "rcrs_node": "H2a2a1",
        "nodes": [
            {"name": "H2a2a1", "parent_name": "", "mutations": []},
            {"name": "A", "parent_name": "B", "mutations": ["152C"]},
            {"name": "B", "parent_name": "A", "mutations": ["263G"]},
        ],
    }
    with pytest.raises(ValueError, match="Disconnected cycle"):
        build_mt_tree(cyclic_mt, tmp_path / "cyc_mt")

    # 3. --prune-archaic drops Denisovans AND its descendants while keeping Modern_Humans.
    nodes, mutations = _synthetic_y_snapshot()
    nodes.append({"name": "Denisova_Sub", "parent_name": "Denisovans"})
    out_pruned = tmp_path / "pruned_y"
    build_y_tree(nodes, mutations, out_pruned, prune_archaic=True)
    pruned_tree = json.loads((out_pruned / "tree.json").read_text(encoding="utf-8"))
    assert "Denisovans" not in pruned_tree
    assert "Denisova_Sub" not in pruned_tree
    assert "Modern_Humans" in pruned_tree[ROOT_KEY]

    # 4 & 5. Shorthand SNVs and indels on the rCRS re-rooting spine are rejected.
    shorthand_spine = {
        "version": "1.0",
        "coordinate_reference": "mt-MRCA",
        "rcrs_node": "H2a2a1",
        "tree": {
            "name": "mt-MRCA",
            "mutations": [],
            "children": [{"name": "H2a2a1", "mutations": ["750A"], "children": []}],
        },
    }
    with pytest.raises(ValueError, match="Cannot reverse shorthand SNV"):
        build_mt_tree(shorthand_spine, tmp_path / "short_mt")

    indel_spine = {
        "version": "1.0",
        "coordinate_reference": "mt-MRCA",
        "rcrs_node": "H2a2a1",
        "tree": {
            "name": "mt-MRCA",
            "mutations": [],
            "children": [{"name": "H2a2a1", "mutations": ["309.1C"], "children": []}],
        },
    }
    with pytest.raises(ValueError, match="Cannot safely reverse INS"):
        build_mt_tree(indel_spine, tmp_path / "indel_mt")

    # 6 & 7. Quoted YAML scalars keep version "1.10" as string and names with colons valid;
    #        MT CLI reads JSONL snapshots cleanly.
    rcrs_fa = tmp_path / "rcrs.fasta"
    rcrs_fa.write_text(">chrM\n" + ("A" * 16569) + "\n", encoding="utf-8")
    jsonl_in = tmp_path / "mt_nodes.jsonl"
    jsonl_in.write_text(
        json.dumps({"name": "mt-MRCA", "parent_name": "", "mutations": []})
        + "\n"
        + json.dumps(
            {
                "name": "H2a2a1",
                "parent_name": "mt-MRCA",
                "mutations": [{"pos": 750, "ref": "G", "alt": "A"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    mt_out = tmp_path / "mt_jsonl_out"
    assert (
        build_theytree_main(
            [
                "mt",
                "--input",
                str(jsonl_in),
                "--output",
                str(mt_out),
                "--version",
                "1.10",
                "--name",
                "TheYtree: mtDNA",
                "--rcrs-fasta",
                str(rcrs_fa),
            ]
        )
        == 0
    )
    loaded_mt = haplogrep_trees.file_tree(mt_out / "tree.yaml")
    assert loaded_mt.version == "1.10"
    assert loaded_mt.name == "TheYtree: mtDNA"

    # 8 & 9. Custom MT bundle files are fingerprinted in configured_tree_step(), and
    #        mixed built-in + custom IDs are accepted by analysis_downloads.can_review().
    get_config_path().write_text(
        'haplogrep_tree = "theytree"\n\n'
        "[mt_trees.theytree]\n"
        f"tree = {json.dumps(str(mt_out / 'tree.yaml'))}\n",
        encoding="utf-8",
    )
    reload_settings()
    spec, step_inputs = haplogrep_trees.configured_tree_step()
    assert spec.startswith("theytree-rcrs@1.10")
    assert "mt_tree.theytree.yaml" in step_inputs
    assert "mt_tree.theytree.tree" in step_inputs
    assert "mt_tree.theytree.weights" in step_inputs
    assert "mt_tree.theytree.fasta" in step_inputs

    assert analysis_downloads.can_review(
        "lineage/mt", {"tree": "phylotree-fu-rcrs,theytree"}
    )
    assert not analysis_downloads.can_review(
        "lineage/mt", {"tree_file": str(mt_out / "tree.yaml")}
    )

    # 10. --tree-file overrides a config.toml haplogrep_tree default cleanly.
    from wgsextract_cli.commands.lineage import run_mt_haplogroup

    bad_input = tmp_path / "not_a_bam.fastq"
    bad_input.write_text("x", encoding="utf-8")
    # Fails on input type (after tree/tree_file validation), NOT on mutual exclusion.
    with pytest.raises(WGSExtractError, match="--input must be a BAM"):
        run_mt_haplogroup(
            LineageMtParams(
                input=bad_input,
                tree="theytree",
                tree_file=mt_out / "tree.yaml",
            )
        )


def test_2772_zenodo_zip_csv_format_with_bom_comments_and_per_build_alleles(
    tmp_path: Path,
) -> None:
    zip_path = tmp_path / "theytree_com_ysnp_data_v0.0.26_20261201.zip"
    struct_csv = (
        '\ufeff"# Copyright (c) TheYtree Project"\n'
        "# License: CC BY 4.0\n"
        "parentname,name,ages,is_t2t,addtime,updatetime\n"
        ",ROOT,700000,0,2020-01-01,2026-12-01\n"
        "ROOT,A0-T,150980,0,2020-01-01,2026-12-01\n"
        "A0-T,O-M122,29680,0,2020-01-01,2026-12-01\n"
        "MISSING_PARENT,R-ORPHAN,1000,0,2020-01-01,2026-12-01\n"
    )
    snp_csv = (
        '\ufeff"# Copyright (c) TheYtree Project"\n'
        "# License: CC BY 4.0\n"
        "haplogroup,snpname,location_hg19,ref_hg19,alt_hg19,"
        "location_hg38,ref_hg38,alt_hg38,location_t2t2,ref_t2t2,alt_t2t2,"
        "is_combbed_area,is_bad_region,is_ancestor\n"
        "A0-T,A4737,6100000,T,G,6252470,T,G,10221004,A,C,1,0,1\n"
        "O-M122,M122,21764674,A,G,19602788,A,G,20509352,A,G,1,0,0\n"
        "O-M122,BAD_SNP,100,A,G,100,A,G,100,A,G,0,1,0\n"
    )
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("tree/theytree_com_tree_structure_v0.0.26.csv", struct_csv)
        zf.writestr("tree/theytree_com_tree_snp_relations_v0.0.26.csv", snp_csv)

    out_dir = tmp_path / "zenodo_out"
    assert (
        build_theytree_main(
            [
                "y",
                "--snapshot",
                str(zip_path),
                "--drop-orphans",
                "--pack-version",
                "v0.0.26",
                "--pack-date",
                "2026-12-01",
                "--output",
                str(out_dir),
            ]
        )
        == 0
    )
    audit = json.loads((out_dir / "audit.json").read_text(encoding="utf-8"))
    assert audit["dropped_orphans"] == ["R-ORPHAN"]
    assert audit["mutation_stats"]["skipped_badregion"] == 1
    assert (out_dir / "theytree-tree-v0.0.26.tar.gz").is_file()
    trees_entry = json.loads((out_dir / "trees_entry.json").read_text(encoding="utf-8"))
    assert trees_entry["license"] == "CC-BY-4.0"
    assert trees_entry["version"] == "v0.0.26"
    assert trees_entry["builds"] == ["hg19", "hg38", "t2t"]
    assert trees_entry["tree"] == "tree.json"
    assert trees_entry["positions"] == "positions/{build}.txt"
    assert trees_entry["positions_ancient"] == "positions/{build}_ancient.txt"
    assert trees_entry["qc"] == "none"
    assert "tree.json" in trees_entry["modules"]["tree"]["files"]
    assert "positions/hg38.txt" in trees_entry["modules"]["positions"]["files"]
    assert "positions/hg38_ancient.txt" in trees_entry["modules"]["positions"]["files"]
    assert (out_dir / "theytree-tree-v0.0.26.tar.gz").is_file()
    assert (out_dir / "theytree-positions-v0.0.26.tar.gz").is_file()

    # Per-build alleles preserve inversion complementation (T->G on hg38, A->C on t2t).
    hg38_txt = (out_dir / "positions" / "hg38.txt").read_text(encoding="utf-8")
    t2t_txt = (out_dir / "positions" / "t2t.txt").read_text(encoding="utf-8")
    assert "chrY\tA4737\tA0-T\t6252470\tT->G\tT\tG" in hg38_txt
    assert "chrY\tA4737\tA0-T\t10221004\tA->C\tA\tC" in t2t_txt
    assert "BAD_SNP" not in hg38_txt


def test_2772_trees_entry_loads_via_yleaf_ensure_tree_with_qc_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    from scripts.build_theytree_tree import write_y_pack
    from wgsextract_cli.ydna.yleaf_native import custom_trees as ycustom
    from wgsextract_cli.ydna.yleaf_native import trees as ytrees

    nodes, mutations = _synthetic_y_snapshot()
    pack_dir = tmp_path / "pack"
    build_y_tree(nodes, mutations, pack_dir, exclude_mf=True, prune_archaic=True)
    entry = write_y_pack(pack_dir, version="v0.0.26", release_date="2026-12-01")

    # Pre-populate extracted modules in a clean reference library (offline).
    lib = tmp_path / "ref_lib"
    monkeypatch.setitem(ytrees.MANIFEST["trees"], "theytree_test", entry)
    monkeypatch.setattr(ycustom, "TREE_IDS", (*ycustom.TREE_IDS, "theytree_test"))
    for mod, archive_name in (
        ("tree", "theytree-tree-v0.0.26.tar.gz"),
        ("positions", "theytree-positions-v0.0.26.tar.gz"),
    ):
        dest = ytrees.module_root("theytree_test", mod, lib)
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(pack_dir / archive_name, "r:gz") as tar:
            tar.extractall(dest, filter="data")

    loaded = ytrees.ensure_tree("theytree_test", "t2t", library=lib)
    assert loaded.tree_file.is_file()
    assert loaded.positions_files["t2t"].is_file()
    assert loaded.ancient_files["t2t"].is_file()
    assert loaded.qc.backbone is None
    assert loaded.qc.tables is None
    assets = ytrees.tree_download_assets("theytree_test", "t2t", library=lib)
    assert [a.label for a in assets] == [
        "theytree_test tree",
        "theytree_test positions",
    ]


def test_2772_mt_back_mutation_notation_and_config_origin_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Structured notation + back_mutation=True preserves '!' in notation.
    bm = normalize_mt_mutation({"notation": "T152C", "back_mutation": True})
    assert len(bm) == 1
    assert bm[0].notation == "152C!"
    assert bm[0].back is True

    # 2. Relative [mt_trees.<id>].tree resolves against the originating config file,
    #    not an unrelated active get_config_path().
    from wgsextract_cli.core import config as core_config

    origin_dir = tmp_path / "origin_cfg"
    other_dir = tmp_path / "other_cfg"
    bundle_dir = origin_dir / "rel_mt"
    bundle_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)
    (bundle_dir / "tree.xml").write_text("<phylotree/>", encoding="utf-8")
    (bundle_dir / "weights.txt").write_text("", encoding="utf-8")
    (bundle_dir / "rcrs.fasta").write_text(
        ">chrM\n" + ("A" * 16569) + "\n", encoding="utf-8"
    )
    (bundle_dir / "tree.yaml").write_text(
        "id: rel-mt\nversion: '1.0'\ntree: tree.xml\nweights: weights.txt\nfasta: rcrs.fasta\n",
        encoding="utf-8",
    )
    origin_cfg = origin_dir / "config.toml"
    origin_cfg.write_text("", encoding="utf-8")
    other_cfg = other_dir / "config.toml"
    other_cfg.write_text("", encoding="utf-8")

    monkeypatch.setitem(
        core_config.settings,
        "mt_trees",
        {"rel": {"tree": "rel_mt/tree.yaml"}},
    )
    monkeypatch.setattr(
        core_config,
        "setting_origins",
        lambda: {"mt_trees.rel.tree": origin_cfg},
    )
    monkeypatch.setattr(core_config, "get_config_path", lambda: other_cfg)

    spec = haplogrep_trees.custom_tree_spec("rel")
    assert spec.path == (bundle_dir / "tree.yaml").resolve()


def test_2772_builtin_theytree_y_registry_and_license() -> None:
    from wgsextract_cli.policy import resource_license
    from wgsextract_cli.ydna.yleaf_native import trees as ytrees

    assert "theytree" in ytrees.TREE_IDS
    meta = ytrees.tree_metadata("theytree")
    assert meta["version"] == "v0.0.26"
    assert meta["license"] == "CC-BY-4.0"
    assert meta["qc"] == "none"
    assert set(meta["builds"]) == {"hg19", "hg38", "t2t"}
    assert set(meta["modules"]) == {"tree", "positions"}
    for mod in ("tree", "positions"):
        assert "yleaf-theytree-v0.0.26-1" in meta["modules"][mod]["url"]

    assets = ytrees.tree_download_assets("theytree", "t2t")
    assert [a.label for a in assets] == ["theytree tree", "theytree positions"]
    assert all(a.licenses == ("CC-BY-4.0",) for a in assets)

    lic = resource_license("yleaf:theytree")
    assert lic.license == "CC-BY-4.0"
    assert lic.commercial_status == "allowed"

    # Range notation with back_mutation=True applies '!' to every expanded site.
    bm_range = normalize_mt_mutation({"notation": "8281-8283d", "back_mutation": True})
    assert [m.notation for m in bm_range] == ["8281d!", "8282d!", "8283d!"]
    assert all(m.back for m in bm_range)

    # LineageMtParams.tree_file allows both file and directory selection in UI.
    from dataclasses import fields

    tree_file_field = next(f for f in fields(LineageMtParams) if f.name == "tree_file")
    assert tree_file_field.metadata["wgsextract_param"].path == "file_or_directory"


def test_2772_tree_file_read_scope_and_missing_mt_fasta_rejected(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core import read_scope

    # 1. build_mt_tree without --rcrs-fasta / --support-dir fails instead of writing broken bundle.
    with pytest.raises(ValueError, match="requires rcrs.fasta"):
        build_mt_tree(_synthetic_mt_snapshot(), tmp_path / "no_fasta_mt")

    # 2. _load_tree_yaml enforces read_scope on both tree.yaml and referenced files,
    #    and LineageMtParams.implied_paths() exposes bundle dependencies.
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    secret = outside / "rcrs.fasta"
    secret.write_text(">chrM\n" + ("A" * 16569) + "\n", encoding="utf-8")
    (allowed / "tree.xml").write_text("<phylotree/>", encoding="utf-8")
    (allowed / "weights.txt").write_text("", encoding="utf-8")
    escaping_yaml = allowed / "tree.yaml"
    escaping_yaml.write_text(
        f"id: test\nversion: '1.0'\ntree: tree.xml\nweights: weights.txt\nfasta: {secret}\n",
        encoding="utf-8",
    )

    with read_scope.limited_to(
        lambda p: Path(p).resolve().is_relative_to(allowed.resolve())
    ):
        with pytest.raises(WGSExtractError, match="outside allowed paths"):
            haplogrep_trees.file_tree(escaping_yaml)

    vcf = allowed / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    params = LineageMtParams(input=vcf, tree_file=escaping_yaml)
    implied = [p.resolve() for _, p in params.implied_paths()]
    assert secret.resolve() in implied

    # 3. Symlinked tree.yaml resolves dependencies relative to its real target directory.
    (outside / "tree.xml").write_text("<phylotree/>", encoding="utf-8")
    (outside / "weights.txt").write_text("", encoding="utf-8")
    target_yaml = outside / "target_tree.yaml"
    target_yaml.write_text(
        "id: sym\nversion: '1.0'\ntree: tree.xml\nweights: weights.txt\nfasta: rcrs.fasta\n",
        encoding="utf-8",
    )
    symlink_yaml = allowed / "link_tree.yaml"
    symlink_yaml.symlink_to(target_yaml)
    with read_scope.limited_to(
        lambda p: Path(p).resolve().is_relative_to(allowed.resolve())
    ):
        with pytest.raises(WGSExtractError, match="outside allowed paths"):
            haplogrep_trees.file_tree(symlink_yaml)

    # 4. Explicit SNV dict with omitted ref stays shorthand SNV (not insertion).
    snv_res = normalize_mt_mutation({"pos": 152, "alt": "C", "type": "SNV"})
    assert [m.notation for m in snv_res] == ["152C"]
    assert snv_res[0].kind == "SNV"

    # 5. Recurrent Y positions are not dropped as off-path polarity conflicts.
    from scripts.build_theytree_tree import verify_y_build_alleles

    rec_markers = [
        ("REC_R", "R-M343", 10, "C", "T"),
        ("REC_O", "O-M122", 10, "C", "T"),
    ]
    rec_seq = "A" * 9 + "T" + "A" * 10
    rec_verified, _ = verify_y_build_alleles(
        rec_markers,
        build="hg38",
        fasta_seq=rec_seq,
        parent_of={"ROOT": "", "R-M343": "ROOT", "O-M122": "ROOT"},
        children_map={"ROOT": ["R-M343", "O-M122"], "R-M343": [], "O-M122": []},
    )
    assert len(rec_verified) == 2


def test_read_records_accepts_suffixless_json(tmp_path: Path) -> None:
    from scripts.build_theytree_tree import _read_records

    path = tmp_path / "snapshot"
    path.write_text('[{"name": "ROOT"}]', encoding="utf-8")
    assert _read_records(path) == [{"name": "ROOT"}]
