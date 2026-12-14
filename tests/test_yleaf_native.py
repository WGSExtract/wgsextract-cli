"""Focused tests of Yleaf-derived matching/QC and the verified lazy cache."""

import hashlib
import io
import json
import tarfile
from collections import Counter
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.yleaf_helpers import native_tables as native_tables
from wgsextract_cli.core.results import CommandResult, collecting, load_schema
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.main import main
from wgsextract_cli.ydna.yleaf_native import analysis, data, trees
from wgsextract_cli.ydna.yleaf_native.markers import (
    Call,
    Marker,
    ad_call,
    get_frequencies,
    gt_call,
    match_markers,
    pileup_call,
    read_markers,
    write_marker_tables,
)
from wgsextract_cli.ydna.yleaf_native.predict import (
    Predictor,
    link_markers,
    prediction_row,
    read_yleaf_out_file,
)


def _predictor(tree: str = "yfull") -> Predictor:
    selected = trees.ensure_tree(tree, "hg38")
    return Predictor(selected.tree_file, selected.qc)


def test_vcf_calling_counts_all_alleles_and_rejects_mixed_gt():
    assert ad_call("A", "G,T", "10,9,9") == Call("A", 10, 35.7)
    assert ad_call("A", "G,T", "0,10,10") == Call("G", 10, 50.0)
    assert ad_call("A", "G", ".,.") == Call("A", 0, 0)
    assert gt_call("A", "G,T", "2|1") is None
    assert gt_call("A", "G", "./1") is None


def test_pileup_ignores_indel_payloads_and_mapping_quality_characters():
    counts = get_frequencies("^FAa+12ACGTACGTACGTt-2gcG*$")
    assert counts == {"A": 2, "T": 1, "G": 1, "C": 0, "-": 2, "+": 1}
    assert pileup_call("G", 4, ".,aA") == Call("A", 4, 50)
    # Read threshold uses total pileup depth, not the majority base depth.
    assert pileup_call("N", 10, "AAAAAAAAAT") == Call("A", 10, 90)


def test_matching_filters_sequentially_and_never_infers_failed_observed_sites():
    markers = [Marker("Y", str(p), "R", p, "A>G", "A", "G") for p in range(1, 7)]
    calls = {
        1: Call("G", 0, 100),
        2: Call("T", 20, 100),
        3: Call("G", 9, 100),
        4: Call("G", 10, 89.9),
        5: Call("G", 10, 90),
    }
    passing, failed = match_markers(markers, calls, report_absence=True)
    assert [(o.marker.pos, o.state, o.call.reads) for o in passing] == [
        (5, "D", 10),
    ]
    assert [o.description for o in failed] == [
        "Position with zero reads",
        "Discordant genotype",
        "Below read threshold",
        "Below base majority",
        "Unassessed position",
    ]


def test_scoring_excludes_recurrence_and_approximate_nodes_and_resets_cache(
    native_tables,
):
    predictor = _predictor()
    markers = read_markers(native_tables / "hg38/new_positions.txt")
    assert len(markers) == 9
    calls = {
        pos: Call("G" if pos < 140 or pos >= 151 else "A", 20, 100)
        for pos in (
            100,
            110,
            120,
            130,
            140,
            150,
            151,
            160,
        )
    }
    passing, failed = match_markers(markers, calls)
    ordered = write_marker_tables(
        native_tables, "synthetic", predictor.tree, passing, failed
    )
    linked = link_markers(
        (str(o.marker.pos), o.marker.name, o.marker.haplogroup, o.state)
        for o in ordered
    )
    assert sum(h.nr_total for h in linked.values()) == 6
    scores = predictor.predict(linked)
    assert tuple(scores) == ("R1b1", [], 1.0, 1.0, 1.0, 1.0, 4)
    assert prediction_row("synthetic", linked, scores, "VCF") == [
        "synthetic",
        "R1b1",
        "M-leaf",
        "VCF",
        "6",
        "1.0",
        "1.0",
        "1.0",
        "1.0",
    ]
    # The same predictor instance must not reuse QC1 from the previous sample.
    bad = link_markers([("1", "R", "R", "A"), ("2", "leaf", "R1b1", "D")])
    assert predictor.predict(bad).haplogroup == "NA"


@pytest.mark.parametrize("tree,expected", [("yfull", "R1b1"), ("ftdna", "NA")])
def test_missing_intermediate_ancestors_are_neutral_except_for_ftdna(
    native_tables, tree, expected
):
    predictor = _predictor(tree)
    assert (
        predictor.predict(link_markers([("1", "leaf", "R1b1", "D")])).haplogroup
        == expected
    )


def _y_vcf(
    path: Path,
    positions: tuple[int, ...],
    contig: str = "Y",
    *,
    depth: int | None = 20,
    ancestral: tuple[int, ...] = (),
) -> Path:
    """A single-sample VCF with hemizygous calls at A>G markers."""
    fmt, coverage = ("GT:DP", f":{depth}") if depth is not None else ("GT", "")
    path.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID={contig},length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "".join(
            f"{contig}\t{p}\t.\tA\tG\t50\tPASS\t.\t{fmt}\t{int(p not in ancestral)}{coverage}\n"
            for p in positions
        ),
        encoding="utf-8",
    )
    return path


@needs_tools("samtools", "bcftools")
def test_2117_y_manifest_reports_marker_counts_for_the_called_branch(
    tmp_path: Path, native_tables: Path
) -> None:
    panel = tmp_path / "panel.txt"
    panel.write_text(
        (native_tables / "hg38/new_positions.txt").read_text(encoding="utf-8")
        + "Y\tM-derived\tR1b\t121\tA>G\tA\tG\n"
        + "Y\tM-ancestral\tR1b\t122\tA>G\tA\tG\n",
        encoding="utf-8",
    )
    vcf = _y_vcf(
        tmp_path / "kit.vcf",
        (100, 110, 120, 121, 122, 130, 140, 150, 151, 160),
        ancestral=(122, 130, 140, 150),
    )
    output = tmp_path / "output"
    main([
        "lineage", "y", "--input", str(vcf), "--build", "hg38",
        "--outdir", str(output), "--no-ref-inference", "--pos-file", str(panel),
        "--min-score", "0.6",
    ])  # fmt: skip
    document = json.loads(
        (output / "yleaf/manifests/hg_prediction.hg.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert document["status"] == "ok"
    metrics = document["metrics"]
    assert metrics["haplogroup"].startswith("R1b*(x")
    assert metrics["terminal_derived_markers"] == 2
    assert metrics["terminal_ancestral_markers"] == 1
    assert metrics["path_derived_markers"] == 4
    assert metrics["path_ancestral_markers"] == 1
    assert metrics["qc1_score"] == metrics["qc3_score"] == 1.0
    assert metrics["qc2_score"] == metrics["qc_score"] == pytest.approx(2 / 3)

    validator = Draft202012Validator(load_schema())
    validator.validate(document)
    for key in (
        "terminal_derived_markers",
        "terminal_ancestral_markers",
        "path_derived_markers",
        "path_ancestral_markers",
        "qc1_score",
        "qc2_score",
        "qc3_score",
    ):
        del metrics[key]
    validator.validate(document)


@needs_tools("samtools")
@pytest.mark.parametrize(("depth", "ancient"), [(2, False), (2, True), (4, False)])
def test_1729_y_low_pass_hint_for_bam(tmp_path, native_tables, depth, ancient):
    bases = "".join("G" if i in (0, 10, 20, 30) else "A" for i in range(50))
    reads = [
        f"y{i}\t0\tchrY\t100\t60\t50M\t*\t0\t0\t{bases}\t{'I' * 50}"
        for i in range(depth)
    ]
    bam = sam_to_bam(["@SQ\tSN:chrY\tLN:400", *reads], tmp_path / "kit.bam")
    result = CommandResult(command="lineage y")
    with collecting(result):
        run_wgsextract(
            "lineage", "y", "--input", bam, "--build", "hg38",
            "--outdir", str(tmp_path / "output"), "--min-reads", "2",
            *(["--ancient"] if ancient else []),
        )  # fmt: skip
    hints = [warning for warning in result.warnings if warning.code == "y_low_pass"]
    if depth == 2 and not ancient:
        (hint,) = hints
        assert hint.details["median_marker_reads"] == 2
        assert "--ancient" in hint.message and "new branches" in hint.message
    else:
        assert not hints
    assert result.metrics["haplogroup"] == "R1b1"


@needs_tools("samtools", "bcftools")
@pytest.mark.parametrize("evidence", ["dp", "low_gq_ad", "no_depth"])
def test_1729_y_vcf_hint_requires_observed_depth(tmp_path, native_tables, evidence):
    vcf = _y_vcf(
        tmp_path / "kit.vcf",
        (100, 110, 120, 130),
        depth=None if evidence == "no_depth" else 2,
    )
    if evidence == "low_gq_ad":
        vcf.write_text(
            vcf.read_text(encoding="utf-8")
            .replace(
                "#CHROM",
                '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depth">\n'
                '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
                "#CHROM",
            )
            .replace("\tGT:DP\t1:2\n", "\tGT:AD:GQ\t1:0,2:10\n"),
            encoding="utf-8",
        )
    result = CommandResult(command="lineage y")
    with collecting(result), pytest.raises(WGSExtractError, match="passed QC"):
        run_wgsextract(
            "lineage", "y", "--input", str(vcf), "--build", "hg38",
            "--no-ref-inference", "--outdir", str(tmp_path / "output"),
        )  # fmt: skip
    assert any(warning.code == "y_low_pass" for warning in result.warnings) is (
        evidence != "no_depth"
    )


def _archive(name: str, payload: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as stream:
        entry = tarfile.TarInfo(name)
        entry.size = len(payload)
        stream.addfile(entry, io.BytesIO(payload))
    return buffer.getvalue()


def test_lazy_cache_downloads_selected_build_verifies_and_repairs_corruption(
    tmp_path, monkeypatch
):
    assets = {}
    blobs = {}
    for folder in ("hg19", "hg38", "t2t", "hg_prediction_tables"):
        name, payload = f"{folder}/table.txt", folder.encode()
        blob = _archive(name, payload)
        url = f"https://example.invalid/{folder}.tar.gz"
        blobs[url] = blob
        assets[folder] = {
            "url": url,
            "sha256": hashlib.sha256(blob).hexdigest(),
            "files": {
                name: {
                    "size": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            },
        }
    monkeypatch.setattr(
        data,
        "manifest",
        lambda: {
            "upstream": {"tag": "v4.1.6"},
            "archives": assets,
        },
    )
    downloaded = []

    def download(url, dest, **kwargs):
        blob = blobs[url]
        assert kwargs["expected_sha256"] == hashlib.sha256(blob).hexdigest()
        downloaded.append(url)
        Path(dest).write_bytes(blob)
        return True

    monkeypatch.setattr(data, "download_file", download)
    root = data.ensure_data("hg38", tmp_path)
    assert len(downloaded) == 2 and not (root / "hg19").exists()
    assert data.ensure_data("hg38", tmp_path) == root and len(downloaded) == 2
    (root / "hg38/table.txt").write_text("bad!", encoding="utf-8")
    data.ensure_data("hg38", tmp_path)
    assert (
        len(downloaded) == 3
        and (root / "hg38/table.txt").read_text(encoding="utf-8") == "hg38"
    )
    monkeypatch.setattr(data, "download_file", lambda *a, **k: False)
    with pytest.raises(WGSExtractError, match="offline"):
        data.ensure_data("t2t", tmp_path)


@pytest.mark.parametrize("tree", ["yfull", "isogg"])
def test_unsupported_build_is_reported_before_any_download(tmp_path, monkeypatch, tree):
    # PR #451 review: the yfull pack skipped ensure_data's build check and failed
    # later with FileNotFoundError on the missing marker table.
    def download(*args, **kwargs):
        raise AssertionError("nothing should be downloaded")

    monkeypatch.setattr(trees, "download_file", download)
    monkeypatch.setattr(data, "download_file", download)
    with pytest.raises(WGSExtractError, match="Unsupported Yleaf build: hg37"):
        trees.ensure_tree(tree, "hg37", tmp_path)


def test_archive_with_an_unexpected_path_is_rejected(tmp_path, monkeypatch):
    blob = _archive("../escape", b"bad")
    asset = {
        "url": "https://example.invalid/hg38.tar.gz",
        "sha256": hashlib.sha256(blob).hexdigest(),
        "files": {"hg38/table.txt": {"size": 3, "sha256": "0" * 64}},
    }
    monkeypatch.setattr(
        data,
        "manifest",
        lambda: {
            "upstream": {"tag": "v4.1.6"},
            "archives": {"hg38": asset, "hg_prediction_tables": asset},
        },
    )
    monkeypatch.setattr(
        data, "download_file", lambda _url, dest, **_: Path(dest).write_bytes(blob)
    )
    with pytest.raises(WGSExtractError, match="Unsafe"):
        data.ensure_data("hg38", tmp_path / "lib")
    assert not list(tmp_path.rglob("escape"))


def test_smoke_cache_gate_needs_only_selected_build_and_shared_tables(
    tmp_path, monkeypatch
):
    from tests.smoke_utils import yleaf_tables_cached
    from wgsextract_cli.core.ref_library import assets as reference_assets

    root = tmp_path / "yleaf/v4.1.6"
    monkeypatch.setattr(
        reference_assets, "resolve_reference_library", lambda: str(tmp_path)
    )
    monkeypatch.setattr(
        data,
        "manifest",
        lambda: {
            "upstream": {"tag": "v4.1.6"},
            "archives": {
                key: {"files": {f"{key}/table.txt": {}}}
                for key in ("hg19", "hg38", "t2t", "hg_prediction_tables")
            },
        },
    )
    for folder in ("hg38", "hg_prediction_tables"):
        (root / folder).mkdir(parents=True)
        (root / folder / "table.txt").touch()
    assert yleaf_tables_cached("hg38", "isogg")
    assert not yleaf_tables_cached("hg19", "isogg")
    # The yfull data modules replace the build tables but must be cached.
    assert not yleaf_tables_cached("hg19")
    for module, spec in trees.MANIFEST["trees"]["yfull"]["modules"].items():
        for name in spec["files"]:
            path = trees.module_root("yfull", module, tmp_path) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
    assert yleaf_tables_cached("hg19")
    (root / "hg_prediction_tables/table.txt").unlink()
    assert not yleaf_tables_cached("hg38", "isogg")


@needs_tools("bcftools")
@pytest.mark.parametrize(
    ("ancient", "custom"), [(False, False), (True, False), (False, True)]
)
def test_run_provenance_identifies_the_actual_marker_panel(
    native_tables, tmp_path, ancient, custom
):
    vcf = _y_vcf(tmp_path / "synthetic.vcf", (100, 110, 120, 130))
    selected = trees.ensure_tree("yfull", "hg38").positions("hg38", ancient)
    if custom:
        panel = tmp_path / "custom-panel.txt"
        panel.write_text(
            selected.read_text(encoding="utf-8").replace("M-leaf", "M-custom"),
            encoding="utf-8",
        )
        selected = panel
    output = tmp_path / "results"
    analysis.analyze(
        vcf,
        output,
        build="hg38",
        pos_file=selected if custom else None,
        ancient=ancient,
        no_ref_inference=True,
    )
    metadata = json.loads((output / "run.json").read_text(encoding="utf-8"))
    assert metadata["ancient"] is ancient
    assert metadata["marker_panel"] == {
        "source": "custom" if custom else "data-module",
        "identifier": selected.name
        if custom
        else selected.relative_to(native_tables).as_posix(),
        "sha256": hashlib.sha256(selected.read_bytes()).hexdigest(),
    }
    assert metadata["tree"]["version"] == trees.MANIFEST["trees"]["yfull"]["version"]


@needs_tools("bcftools")
@pytest.mark.parametrize(
    ("tree", "site"), [("ftdna", "familytreedna.com"), ("isogg", "isogg.org")]
)
def test_864_run_records_where_a_trees_rights_were_checked(
    native_tables, tmp_path, tree, site
):
    """Issue #864: FTDNA and ISOGG trees were labelled "license unspecified"
    with no record of their sources' published terms."""
    vcf = _y_vcf(tmp_path / "synthetic.vcf", (100, 110, 120, 130))
    analysis.analyze(
        vcf, tmp_path / "out", build="hg38", tree=tree, no_ref_inference=True
    )
    recorded = json.loads((tmp_path / "out" / "run.json").read_text(encoding="utf-8"))[
        "tree"
    ]
    assert recorded["license"] != "unspecified"
    assert site in recorded["terms"] and "checked 20" in recorded["terms"]


def test_2609_yleaf_packs_ship_no_liftover_chains() -> None:
    """Native Yleaf never reads liftOver chains, so the packs carry none and no
    chain licence is recorded (#2609)."""
    assets = data.manifest()
    assert "third_party" not in assets
    assert not [
        name
        for archive in assets["archives"].values()
        for name in archive["files"]
        if "chain" in name.lower() or "README" in name
    ]
    assert "-" in assets["release_tag"].removeprefix("yleaf-data-")


def test_2609_chain_an_older_pack_installed_is_left_alone(tmp_path, monkeypatch):
    """A chain an older pack installed beside the tables stays as it is: the
    tables still verify, so nothing is downloaded, removed or replaced."""
    payload = b"x"
    files = {
        "t2t/table.txt": {"size": 1, "sha256": hashlib.sha256(payload).hexdigest()}
    }
    pred = {"hg_prediction_tables/t.txt": files["t2t/table.txt"]}
    monkeypatch.setattr(
        data,
        "manifest",
        lambda: {
            "upstream": {"tag": "v4.1.6"},
            "archives": {
                "t2t": {"url": "https://example.invalid/t2t.tar.gz", "files": files},
                "hg_prediction_tables": {
                    "url": "https://example.invalid/p.tar.gz",
                    "files": pred,
                },
            },
        },
    )

    def no_download(*_args, **_kwargs):
        raise AssertionError("verified tables must not be downloaded")

    monkeypatch.setattr(data, "download_file", no_download)
    root = tmp_path / "yleaf" / "v4.1.6"
    for name in (*files, *pred):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(payload)
    legacy = root / "t2t" / "hg38ToHs1.over.chain.gz"
    legacy.write_bytes(b"legacy chain")
    assert data.ensure_data("t2t", tmp_path) == root
    assert legacy.read_bytes() == b"legacy chain"


@pytest.mark.parametrize("module", ["tree", "positions"])
def test_2609_same_version_repacks_install_side_by_side(tmp_path, monkeypatch, module):
    """PR #2676 review: a repack under the same tree version (as
    yleaf-yfull-v14.06.0-2 is) gets its own folder, so a process still on the
    earlier release never has its payload replaced under it."""
    spec = trees.MANIFEST["trees"]["yfull"]["modules"][module]
    current = trees.module_root("yfull", module, tmp_path)
    assert current.name == spec["sha256"]
    monkeypatch.setitem(spec, "sha256", "0" * 64)
    earlier = trees.module_root("yfull", module, tmp_path)
    assert earlier.parent == current.parent and earlier != current
    assert trees.module_archive_path("yfull", module, tmp_path).name == (
        f"{spec['folder']}-{'0' * 64}.tar.gz"
    )


@needs_tools("bcftools")
def test_analysis_clears_previous_result_on_failed_run(native_tables, tmp_path):
    vcf = _y_vcf(tmp_path / "no-y.vcf", (), contig="X")
    output = tmp_path / "results"
    output.mkdir()
    (output / "hg_prediction.hg").write_text("old", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="no records on chromosome Y"):
        analysis.analyze(vcf, output, build="hg38", no_ref_inference=True)
    assert not (output / "hg_prediction.hg").exists()


@pytest.mark.parametrize("tree", ("yfull", "ftdna", "isogg"))
def test_upstream_v416_prediction_parity(native_tables, request, monkeypatch, tree):
    """Optional live parity; no upstream package or 447 MB download required in CI."""
    checkout = request.config.getoption("--yleaf-upstream")
    if not checkout:
        pytest.skip(
            "Pass --yleaf-upstream <v4.1.6 checkout> to compare tagged upstream."
        )
    monkeypatch.syspath_prepend(str(Path(checkout).resolve()))
    from yleaf import predict_haplogroup as upstream
    from yleaf import yleaf_constants

    monkeypatch.setattr(
        yleaf_constants, "HG_PREDICTION_FOLDER", native_tables / "hg_prediction_tables"
    )
    tree_path = trees.ensure_tree(tree, "hg38").tree_file
    monkeypatch.setattr(upstream, "QC1_SCORE_CACHE", {})
    upstream.read_backbone_groups(tree_path)
    rows = [
        ("100", "M-R", "R", "D"),
        ("110", "M-R1", "R1", "D"),
        ("120", "M-R1b", "R1b", "D"),
        ("130", "M-leaf", "R1b1", "D"),
        ("140", "M-child", "R1b2", "A"),
        ("150", "M-C", "C", "A"),
    ]
    haplotypes = {}
    for _, marker, hg, state in rows:
        haplotypes.setdefault(hg, upstream.HgMarkersLinker()).add(marker, state)
    expected = upstream.get_most_likely_haplotype(
        upstream.Tree(tree_path),
        haplotypes,
        0.95,
    )
    result = _predictor(tree).predict(link_markers(rows))
    assert tuple(result) == expected


def test_saved_marker_table_prediction_parity(request, tmp_path):
    """Replay QC and optionally extraction against supplied upstream real output."""
    folder = request.config.getoption("--yleaf-parity-output")
    if not folder:
        pytest.skip(
            "Pass --yleaf-parity-output <upstream run> and --yleaf-library <data root>."
        )
    library = request.config.getoption("--yleaf-library")
    if not library:
        pytest.fail("--yleaf-library is required with --yleaf-parity-output")
    import csv

    with (Path(folder) / "hg_prediction.hg").open(encoding="utf-8") as stream:
        expected = list(csv.DictReader(stream, delimiter="\t"))
    for row in expected:
        sample = row["Sample_name"]
        linked = read_yleaf_out_file(Path(folder) / sample / f"{sample}.out")
        predictor = Predictor(
            Path(library) / "hg_prediction_tables" / "tree.json",
            trees.qc_rules("yfull", Path(library)),
        )
        actual = dict(
            zip(
                analysis.PREDICTION_HEADER,
                prediction_row(
                    sample, linked, predictor.predict(linked), row["Total_reads"]
                ),
                strict=True,
            )
        )
        for key in ("Hg", "Valid_markers", "QC-score", "QC-1", "QC-2", "QC-3"):
            assert actual[key] == row[key], (sample, key, actual[key], row[key])
    input_path = request.config.getoption("--yleaf-parity-input")
    if not input_path:
        return
    build = request.config.getoption("--yleaf-parity-build")
    if not build:
        pytest.fail("--yleaf-parity-build is required with --yleaf-parity-input")
    reference = request.config.getoption("--yleaf-parity-ref")
    root = Path(library)
    upstream_tree = trees.YleafTree(
        id="yfull",
        name="Yleaf v4.1.6",
        version="v4.1.6",
        date="",
        license="",
        source=library,
        tree_file=root / "hg_prediction_tables" / "tree.json",
        positions_files={build: root / build / "new_positions.txt"},
        qc=trees.qc_rules("yfull", root),
        origin="yleaf-data",
        root=root,
    )
    result = analysis.analyze(
        Path(input_path),
        tmp_path / "native",
        build=build,
        tree=upstream_tree,
        reference=Path(reference) if reference else None,
        no_ref_inference=not reference,
        assume_reference=bool(reference)
        and Path(input_path).name.lower().endswith((".vcf", ".vcf.gz", ".bcf")),
    )
    with result.open(encoding="utf-8") as stream:
        extracted = list(csv.DictReader(stream, delimiter="\t"))
    assert len(extracted) == len(expected)
    for row, actual in zip(expected, extracted, strict=True):
        for key in row:
            if key != "Hg_marker":  # Upstream truncates an unordered marker set.
                assert actual[key] == row[key], (key, actual[key], row[key])
        sample = row["Sample_name"]
        for suffix in ("out", "fmf"):

            def rows(path):
                with path.open(encoding="utf-8") as stream:
                    return Counter(
                        tuple(
                            (
                                key,
                                float(value)
                                if key in ("reads", "called_perc") and value != "NA"
                                else value,
                            )
                            for key, value in item.items()
                        )
                        for item in csv.DictReader(stream, delimiter="\t")
                    )

            assert rows(Path(folder) / sample / f"{sample}.{suffix}") == rows(
                result.parent / sample / f"{sample}.{suffix}"
            ), suffix


def test_analyze_extra_trees_shares_extraction_and_handles_primary_na(
    tmp_path, monkeypatch
):
    """Multi-tree Yleaf runs extract evidence once, match standalone calls,
    and report a successful secondary tree when the primary tree returns NA."""
    from wgsextract_cli.api._specs.lineage import LineageYParams
    from wgsextract_cli.commands._lineage.ydna import run_y_haplogroup
    from wgsextract_cli.core import execution_context
    from wgsextract_cli.core.results import CommandResult

    tree_a_json = tmp_path / "tree_a.json"
    tree_a_json.write_text(
        json.dumps(
            {
                'ROOT (Y-Chromosome "Adam")': ["R"],
                "R": ["R1"],
                "R1": ["R1b"],
                "R1b": [],
            }
        ),
        encoding="utf-8",
    )
    pos_a = tmp_path / "pos_a.txt"
    pos_a.write_text(
        "chrY\tM1\tR\t100\tA->G\tA\tG\n"
        "chrY\tM2\tR1\t110\tA->G\tA\tG\n"
        "chrY\tM3\tR1b\t120\tA->G\tA\tG\n",
        encoding="utf-8",
    )
    tree_b_json = tmp_path / "tree_b.json"
    tree_b_json.write_text(
        json.dumps(
            {
                'ROOT (Y-Chromosome "Adam")': ["J"],
                "J": ["J2"],
                "J2": [],
            }
        ),
        encoding="utf-8",
    )
    pos_b = tmp_path / "pos_b.txt"
    pos_b.write_text(
        "chrY\tM10\tJ\t200\tC->T\tC\tT\nchrY\tM11\tJ2\t210\tC->T\tC\tT\n",
        encoding="utf-8",
    )
    tree_a = trees.YleafTree(
        id="yfull",
        name="YFull Synthetic",
        version="1.0",
        date="2026-01-01",
        license="MIT",
        source=str(tmp_path),
        tree_file=tree_a_json,
        positions_files={"hg38": pos_a},
        qc=trees.QcRules(),
        origin="test",
        root=tmp_path,
    )
    tree_b = trees.YleafTree(
        id="ftdna",
        name="FTDNA Synthetic",
        version="2.0",
        date="2026-02-01",
        license="Non-commercial",
        source=str(tmp_path),
        tree_file=tree_b_json,
        positions_files={"hg38": pos_b},
        qc=trees.QcRules(),
        origin="test",
        root=tmp_path,
    )
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "##contig=<ID=chrY,length=57227415>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chrY\t100\t.\tA\tG\t99\tPASS\t.\tGT:DP\t1/1:20\n"
        "chrY\t110\t.\tA\tG\t99\tPASS\t.\tGT:DP\t1/1:20\n"
        "chrY\t120\t.\tA\tG\t99\tPASS\t.\tGT:DP\t1/1:20\n"
        "chrY\t200\t.\tC\tT\t99\tPASS\t.\tGT:DP\t1/1:20\n"
        "chrY\t210\t.\tC\tT\t99\tPASS\t.\tGT:DP\t1/1:20\n",
        encoding="utf-8",
    )
    extract_calls = 0
    from wgsextract_cli.ydna.yleaf_native import vcf_calls as yleaf_vcf_calls

    real_run_command = yleaf_vcf_calls.run_command

    def counting_run_command(cmd, *args, **kwargs):
        nonlocal extract_calls
        if cmd and list(cmd[:3]) == ["bcftools", "view", "-h"]:
            extract_calls += 1
        return real_run_command(cmd, *args, **kwargs)

    monkeypatch.setattr(yleaf_vcf_calls, "run_command", counting_run_command)

    # 1. Combined run vs standalone runs.
    analysis.analyze(
        vcf,
        tmp_path / "combined",
        build="hg38",
        tree=tree_a,
        extra_trees=[tree_b],
        no_ref_inference=True,
    )
    assert extract_calls == 1
    combined_calls = json.loads(
        (tmp_path / "combined" / "run.json").read_text(encoding="utf-8")
    )["tree_calls"]
    assert [c["id"] for c in combined_calls] == ["yfull", "ftdna"]

    analysis.analyze(
        vcf, tmp_path / "solo_a", build="hg38", tree=tree_a, no_ref_inference=True
    )
    analysis.analyze(
        vcf, tmp_path / "solo_b", build="hg38", tree=tree_b, no_ref_inference=True
    )
    solo_a = json.loads((tmp_path / "solo_a" / "run.json").read_text(encoding="utf-8"))[
        "tree_calls"
    ][0]
    solo_b = json.loads((tmp_path / "solo_b" / "run.json").read_text(encoding="utf-8"))[
        "tree_calls"
    ][0]
    assert combined_calls[0]["haplogroup"] == solo_a["haplogroup"] == "R1b"
    assert combined_calls[1]["haplogroup"] == solo_b["haplogroup"] == "J2"
    assert combined_calls[0]["qc_score"] == solo_a["qc_score"]
    assert combined_calls[1]["qc_score"] == solo_b["qc_score"]

    # 2. Primary returns NA while secondary succeeds: runner reports secondary tree.
    vcf_b_only = tmp_path / "b_only.vcf"
    vcf_b_only.write_text(
        "##fileformat=VCFv4.2\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "##contig=<ID=chrY,length=57227415>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chrY\t200\t.\tC\tT\t99\tPASS\t.\tGT:DP\t1/1:20\n"
        "chrY\t210\t.\tC\tT\t99\tPASS\t.\tGT:DP\t1/1:20\n",
        encoding="utf-8",
    )
    real_analyze = analysis.analyze
    monkeypatch.setattr(
        analysis,
        "analyze",
        lambda path, outdir, **kw: real_analyze(
            path,
            outdir,
            build="hg38",
            tree=tree_a,
            extra_trees=[tree_b],
            no_ref_inference=True,
        ),
    )
    monkeypatch.setattr(
        "wgsextract_cli.commands._lineage.ydna.verify_dependencies", lambda tools: None
    )
    monkeypatch.setattr(
        "wgsextract_cli.commands._lineage.ydna.log_dependency_info", lambda tools: None
    )
    result = CommandResult(command="lineage y")
    with execution_context.bound(result=result, json_mode=True):
        run_y_haplogroup(
            LineageYParams(
                input=vcf_b_only,
                outdir=tmp_path / "na_out",
                build="hg38",
                tree="yfull,ftdna",
                no_ref_inference=True,
            )
        )
    assert result.metrics["haplogroup"] == "J2"
    assert result.metrics["haplogroup_marker"] == "M11"
    assert result.details["tree"]["id"] == "ftdna"
    assert result.details["tree"]["name"] == "FTDNA Synthetic"
    assert any(
        out.role == "haplogroup_report" and out.path.endswith("out.ftdna.hg")
        for out in result.outputs
    )
    assert [c["haplogroup"] for c in result.details["tree_calls"]] == ["NA", "J2"]
