"""Issue #503: the yfull tree's CC-BY-4.0 tree and CC-BY-SA YBrowse-derived
marker tables are separate data modules, each pinned and fetched only when a
run needs it. Served from a local HTTP server; real bcftools on a synthetic VCF."""

import hashlib
import io
import json
import logging
import tarfile
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.http_server import RangeServer, serving
from tests.yleaf_helpers import MARKERS, make_data
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.ref_library import downloads
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.ydna.yleaf_native import trees

pytestmark = needs_htslib

TREE = {
    'ROOT (Y-Chromosome "Adam")': ["R"],
    "R": ["R1"],
    "R1": ["R1b"],
    "R1b": ["R1b1"],
    "R1b1": [],
}
TREE_FILES = {"tree.json": json.dumps(TREE).encode(), "LICENSE-YTree.md": b"CC-BY"}
POSITIONS_FILES = {
    "NOTICE-YBrowse.md": b"CC-BY-SA",
    **{
        f"{build}/new_positions{kind}.txt": MARKERS.encode()
        for build in trees.BUILDS
        for kind in ("", "_ancient")
    },
}


def _archive(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as stream:
        for name, payload in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(payload)
            stream.addfile(entry, io.BytesIO(payload))
    return buffer.getvalue()


def _pins(files: dict[str, bytes]) -> dict[str, dict]:
    return {
        name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in files.items()
    }


@pytest.fixture
def served(tmp_path, monkeypatch):
    """The yfull modules on a local server; Yleaf's own data stays synthetic."""
    yleaf = make_data(tmp_path / "yleaf-data")
    isogg = yleaf / "hg38/isogg_positions_hg38.txt"
    isogg.write_text(
        MARKERS + "Y\tM-transition\tR1b1\t135\tC>T\tC\tT\n", encoding="utf-8"
    )
    audit = yleaf / "polarity.json"
    audit_data = json.loads(audit.read_text(encoding="utf-8"))
    audit_data["tables"]["isogg/hg38"]["sha256"] = hashlib.sha256(
        isogg.read_bytes()
    ).hexdigest()
    audit.write_text(json.dumps(audit_data), encoding="utf-8")
    archives = {
        "tree": ("yfull-tree-1.0.tar.gz", TREE_FILES),
        "positions": ("yfull-ybrowse-positions-1.0.tar.gz", POSITIONS_FILES),
        "polarity": (
            "y-polarity-1.0.tar.gz",
            {"polarity.json": (yleaf / "polarity.json").read_bytes()},
        ),
    }
    blobs = {name: _archive(files) for name, files in archives.values()}
    monkeypatch.setattr(trees, "ensure_data", lambda *a, **k: yleaf)
    monkeypatch.setattr(downloads.time, "sleep", lambda s: None)
    library = tmp_path / "reflib"
    config = get_config_path()
    config.write_text(
        f"reference_library = {json.dumps(library.as_posix())}\n"
        + config.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    reload_settings()
    with serving(None, blobs) as server:
        modules = {
            module: {
                "folder": name.removesuffix("-1.0.tar.gz"),
                "license": module,
                "notice": f"Downloading the {module} module (licence {module}).",
                "url": server.url_for(name),
                "sha256": hashlib.sha256(blobs[name]).hexdigest(),
                "files": _pins(files),
            }
            for module, (name, files) in archives.items()
        }
        meta = {**trees.MANIFEST["trees"]["yfull"], "version": "1.0"}
        meta.update(
            data="modules",
            modules={key: modules[key] for key in ("tree", "positions")},
        )
        monkeypatch.setitem(trees.MANIFEST["trees"], "yfull", meta)
        for tree in ("ftdna", "isogg"):
            monkeypatch.setitem(
                trees.MANIFEST["trees"],
                tree,
                {
                    **trees.MANIFEST["trees"][tree],
                    "modules": {"polarity": modules["polarity"]},
                },
            )
        server.library = library  # type: ignore[attr-defined]
        yield server


@pytest.fixture
def kit(tmp_path) -> str:
    plain = tmp_path / "kit.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chrY,length=57227415>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tkit\n"
        + "".join(
            f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t1:20\n"
            for pos in (100, 110, 120, 130)
        )
        + "chrY\t135\t.\tC\tT\t50\tPASS\t.\tGT:DP\t1:20\n",
        encoding="utf-8",
    )
    return bgzip_index(plain)


def _call(kit, outdir, *argv) -> str:
    run_wgsextract(
        "lineage", "y", "--input", kit, "--outdir", str(outdir),
        "--no-ref-inference", "--build", "hg38", *argv,
    )  # fmt: skip
    rows = (outdir / "yleaf/hg_prediction.hg").read_text(encoding="utf-8").splitlines()
    return rows[1].split("\t")[1]


def _installed(server) -> set[str]:
    return {
        spec["folder"]
        for module, spec in trees.MANIFEST["trees"]["yfull"]["modules"].items()
        if trees.module_root("yfull", module, server.library).is_dir()
    }


def test_other_trees_never_fetch_either_yfull_module(served, kit, tmp_path):
    # Issue #1168: the new independent polarity module still needs explicit
    # consent. It does not fetch either YFull tree/positions module.
    with pytest.raises(WGSExtractError, match="--download"):
        _call(kit, tmp_path / "offline", "--tree", "isogg")
    assert not served.paths
    assert _call(kit, tmp_path / "out", "--tree", "isogg", "--download") == "R1b1"
    assert set(served.paths) == {"y-polarity-1.0.tar.gz"}
    assert _installed(served) == set()
    served.paths.clear()
    assert _call(kit, tmp_path / "cached", "--tree", "isogg") == "R1b1"
    assert not served.paths


def test_issue1168_polarity_module_is_shared_offline_between_trees(
    served: RangeServer, kit: str, tmp_path: Path
) -> None:
    _call(kit, tmp_path / "first", "--tree", "isogg", "--download")
    assert set(served.paths) == {"y-polarity-1.0.tar.gz"}
    served.paths.clear()
    _call(kit, tmp_path / "second", "--tree", "ftdna")
    assert not served.paths
    first = json.loads((tmp_path / "first/yleaf/run.json").read_text(encoding="utf-8"))
    second = json.loads(
        (tmp_path / "second/yleaf/run.json").read_text(encoding="utf-8")
    )
    assert (
        first["marker_panel"]["polarity"]["sha256"]
        == second["marker_panel"]["polarity"]["sha256"]
    )


def test_issue1168_isogg_ancient_keeps_evidence_from_its_shared_panel(
    served: RangeServer, kit: str, tmp_path: Path
) -> None:
    assert _call(kit, tmp_path / "regular", "--tree", "isogg", "--download") == "R1b1"
    assert _call(kit, tmp_path / "ancient", "--tree", "isogg", "--ancient") == "R1b1"
    regular = (tmp_path / "regular/yleaf/kit/kit.out").read_text(encoding="utf-8")
    assert "\t135\tM-transition\tR1b1\tC>T\t" in regular
    assert (tmp_path / "ancient/yleaf/kit/kit.out").read_text(
        encoding="utf-8"
    ) == regular


def test_yfull_with_own_markers_fetches_only_the_tree_module(served, kit, tmp_path):
    panel = tmp_path / "panel.txt"
    panel.write_text(MARKERS, encoding="utf-8")
    assert (
        _call(kit, tmp_path / "out", "--download", "--pos-file", str(panel)) == "R1b1"
    )
    assert set(served.paths) == {"yfull-tree-1.0.tar.gz"}
    assert _installed(served) == {"yfull-tree"}


def test_yfull_fetches_both_modules_once_with_a_licence_notice(
    served, kit, tmp_path, caplog
):
    caplog.set_level(logging.INFO)
    assert _call(kit, tmp_path / "first", "--download") == "R1b1"
    assert _installed(served) == {"yfull-tree", "yfull-ybrowse-positions"}
    tree = trees.module_root("yfull", "tree", served.library)
    assert sorted(p.name for p in tree.iterdir()) == sorted(TREE_FILES)
    notices = [r.message for r in caplog.records if "licence" in r.message]
    assert notices == [
        "Downloading the tree module (licence tree).",
        "Downloading the positions module (licence positions).",
    ]
    fetched = len(served.gets())
    caplog.clear()
    assert _call(kit, tmp_path / "second") == "R1b1"
    assert len(served.gets()) == fetched
    assert not [r for r in caplog.records if "licence" in r.message]


def test_each_module_is_verified_against_its_own_pin(served, kit, tmp_path):
    # A tampered positions archive is refused; the tree module is unaffected.
    good = served.files["yfull-ybrowse-positions-1.0.tar.gz"]
    served.files["yfull-ybrowse-positions-1.0.tar.gz"] = _archive(
        {**POSITIONS_FILES, "hg38/new_positions.txt": b"tampered"}
    )
    with pytest.raises(WGSExtractError, match="yfull-ybrowse-positions 1.0"):
        _call(kit, tmp_path / "bad", "--download")
    assert _installed(served) == {"yfull-tree"}
    positions = trees.module_root("yfull", "positions", served.library)
    assert not positions.exists()

    # A corrupted installed table is replaced from its own module only.
    served.files["yfull-ybrowse-positions-1.0.tar.gz"] = good
    assert _call(kit, tmp_path / "ok", "--download") == "R1b1"
    (positions / "hg38/new_positions.txt").write_text("corrupt", encoding="utf-8")
    served.paths.clear()
    assert _call(kit, tmp_path / "repaired", "--download") == "R1b1"
    assert set(served.paths) == {"yfull-ybrowse-positions-1.0.tar.gz"}
    assert (positions / "hg38/new_positions.txt").read_text(encoding="utf-8") == MARKERS
