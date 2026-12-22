"""Issue 2167: opt-in, pinned installation of the published mitoLEAF table."""

import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.fakes.in_process_cli import run_cli_in_process
from tests.http_server import RangeServer
from wgsextract_cli import api
from wgsextract_cli.api.data import (
    DataCheckParams,
    DataGetParams,
    DataListParams,
    DataRemoveParams,
    DataStatusParams,
)
from wgsextract_cli.commands.ref.library_status import _mitoleaf_status
from wgsextract_cli.core import mitoleaf
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.execution_context import bound
from wgsextract_cli.core.network_policy import DownloadRequired
from wgsextract_cli.core.utils import WGSExtractError


@pytest.fixture
def synthetic_table(monkeypatch):
    """Installer tests need bytes, not a redistributed copy of the dataset."""
    payload = b"synthetic mitoLEAF reference payload\n"
    monkeypatch.setattr(mitoleaf, "SIZE", len(payload))
    monkeypatch.setattr(mitoleaf, "SHA256", hashlib.sha256(payload).hexdigest())
    return payload


def test_mitoleaf_missing_table_requires_download_permission(tmp_path):
    with bound(allow_downloads=False):
        with pytest.raises(DownloadRequired, match="data get mitoleaf"):
            mitoleaf.ensure_table(tmp_path)
    assert not (tmp_path / "mitoleaf").exists()


def test_mitoleaf_get_check_remove_and_offline_reuse(
    tmp_path, monkeypatch, synthetic_table
):
    downloads = []

    def download(url, dest, **kwargs):
        assert kwargs["expected_sha256"] == mitoleaf.SHA256
        assert kwargs["resolve_release_digest"] is False
        downloads.append(url)
        Path(dest).write_bytes(synthetic_table)
        return True

    monkeypatch.setattr(mitoleaf, "download_file", download)
    installed = api.data.get(DataGetParams(dataset="mitoleaf", ref=tmp_path))
    assert installed.exit_code == 0
    path = mitoleaf.table_path(tmp_path)
    assert path.read_bytes() == synthetic_table
    assert downloads == [mitoleaf.URL]
    assert _mitoleaf_status(str(tmp_path))["installed"] is True
    with bound(allow_downloads=False):
        assert mitoleaf.ensure_table(tmp_path) == path
    assert downloads == [mitoleaf.URL]
    checked = api.data.check(DataCheckParams(dataset="mitoleaf", ref=tmp_path))
    assert checked.exit_code == 0
    removed = api.data.remove(DataRemoveParams(dataset="mitoleaf", ref=tmp_path))
    assert removed.exit_code == 0
    assert not path.exists()
    assert _mitoleaf_status(str(tmp_path))["installed"] is False


def test_mitoleaf_corrupt_table_is_not_repaired_without_permission(
    tmp_path, synthetic_table
):
    path = mitoleaf.table_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"!" * len(synthetic_table))
    with bound(allow_downloads=False):
        with pytest.raises(DownloadRequired):
            mitoleaf.ensure_table(tmp_path)
    assert path.read_bytes() == b"!" * len(synthetic_table)
    result = api.data.check(
        DataCheckParams(dataset="mitoleaf", ref=tmp_path), check=False
    )
    assert result.exit_code != 0
    assert result.error is not None
    assert "SHA-256" in result.error.message


def test_mitoleaf_failed_download_does_not_claim_installation(tmp_path, monkeypatch):
    monkeypatch.setattr(mitoleaf, "download_file", lambda *a, **k: False)
    with bound(allow_downloads=True):
        with pytest.raises(WGSExtractError, match="Cannot download"):
            mitoleaf.ensure_table(tmp_path)
    assert _mitoleaf_status(str(tmp_path))["installed"] is False


def test_mitoleaf_bad_download_fails_verification(tmp_path, monkeypatch):
    def download(url, dest, **kwargs):
        Path(dest).write_bytes(b"invalid spreadsheet")
        return True

    monkeypatch.setattr(mitoleaf, "download_file", download)
    with bound(allow_downloads=True):
        with pytest.raises(WGSExtractError, match="failed verification"):
            mitoleaf.ensure_table(tmp_path)


def test_mitoleaf_rights_identify_pinned_version_and_credit():
    rights = (
        Path(__file__).parents[1]
        / "src/wgsextract_cli/assets/resource_terms/rights.json"
    )
    record = next(
        r
        for r in json.loads(rights.read_text())["records"]
        if r["catalog"] == "mitoleaf"
    )
    assert record["entries"] == [mitoleaf.VERSION]
    assert record["license"] == "CC-BY-4.0"
    assert mitoleaf.VERSION in record["source_url"]
    assert "15124030" in mitoleaf.CREDIT
    assert "Huber" in record["attribution"]


def test_mitoleaf_removal_waits_for_installation(
    tmp_path, monkeypatch, synthetic_table
):
    downloading = threading.Event()
    finish_download = threading.Event()
    removing = threading.Event()
    acquired_remove_lock = threading.Event()
    real_lock = mitoleaf.build_lock
    lock_paths = {}

    @contextmanager
    def observed_lock(path):
        is_removing = threading.current_thread().name == "mitoleaf-remove"
        lock_paths["remove" if is_removing else "install"] = Path(path)
        if is_removing:
            removing.set()
        with real_lock(path):
            if is_removing:
                acquired_remove_lock.set()
            yield

    def download(url, dest, **kwargs):
        partial = Path(dest + ".partial")
        partial.write_bytes(synthetic_table)
        downloading.set()
        assert finish_download.wait(5)
        partial.rename(dest)
        return True

    def install():
        with bound(allow_downloads=True):
            return mitoleaf.ensure_table(tmp_path)

    monkeypatch.setattr(mitoleaf, "build_lock", observed_lock)
    monkeypatch.setattr(mitoleaf, "download_file", download)
    removed = []
    remover = threading.Thread(
        name="mitoleaf-remove",
        target=lambda: removed.append(mitoleaf.remove_table(tmp_path)),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        installing = pool.submit(install)
        try:
            assert downloading.wait(5)
            remover.start()
            assert removing.wait(5)
            assert lock_paths["install"] == lock_paths["remove"]
            assert not lock_paths["install"].is_relative_to(tmp_path / "mitoleaf")
            assert not acquired_remove_lock.is_set()
            assert Path(str(mitoleaf.table_path(tmp_path)) + ".partial").exists()
        finally:
            finish_download.set()
            if remover.ident is not None:
                remover.join(timeout=5)
        installing.result(timeout=5)
    assert not remover.is_alive()
    assert removed == [True]
    assert not (tmp_path / "mitoleaf").exists()
    assert (tmp_path / ".mitoleaf.lock.guard").exists()


def test_mitoleaf_interrupted_cleanup_leaves_resource_unpublished(
    tmp_path, monkeypatch, synthetic_table
):
    path = mitoleaf.table_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(synthetic_table)
    detached = []

    def interrupted_cleanup(paths):
        (root,) = paths
        detached.append(root)
        assert not path.exists()
        (root / mitoleaf.VERSION / mitoleaf.FILENAME).unlink()
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(mitoleaf.library_removal, "remove", interrupted_cleanup)
        with pytest.raises(KeyboardInterrupt):
            mitoleaf.remove_table(tmp_path)
    assert not _mitoleaf_status(str(tmp_path))["installed"]
    assert detached[0].is_dir()
    assert not mitoleaf.remove_table(tmp_path)

    # A subsequent installer must not publish the half-cleaned directory.
    def download(url, dest, **kwargs):
        Path(dest).write_bytes(synthetic_table)
        return True

    monkeypatch.setattr(mitoleaf, "download_file", download)
    with bound(allow_downloads=True):
        assert mitoleaf.ensure_table(tmp_path).read_bytes() == synthetic_table
    assert detached[0].is_dir()


@pytest.mark.parametrize("dangling", [False, True])
def test_mitoleaf_removal_unlinks_directory_symlink_only(tmp_path, dangling):
    library = tmp_path / "library"
    library.mkdir()
    outside = tmp_path / "outside"
    if not dangling:
        outside.mkdir()
        (outside / "keep").write_text("unrelated data")
    link = library / "mitoleaf"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    assert mitoleaf.remove_table(library)
    assert not link.is_symlink()
    if not dangling:
        assert (outside / "keep").read_text() == "unrelated data"


def test_mitoleaf_missing_removal_is_noop(tmp_path):
    absent_library = tmp_path / "absent"
    assert not mitoleaf.remove_table(absent_library)
    assert not absent_library.exists()
    assert not mitoleaf.remove_table(tmp_path)


def test_mitoleaf_standalone_fasta_overrides_configured_library(
    tmp_path, monkeypatch, synthetic_table
):
    configured = tmp_path / "configured"
    configured.mkdir()
    standalone = tmp_path / "standalone"
    standalone.mkdir()
    fasta = standalone / "reference.fa"
    fasta.write_text(">chr1\nA\n")
    monkeypatch.setitem(settings, "reference_library", str(configured))

    def download(url, dest, **kwargs):
        Path(dest).write_bytes(synthetic_table)
        return True

    monkeypatch.setattr(mitoleaf, "download_file", download)
    api.data.get(DataGetParams(dataset="mitoleaf", ref=fasta))
    path = standalone / "mitoleaf" / mitoleaf.VERSION / mitoleaf.FILENAME
    assert path.read_bytes() == synthetic_table
    assert not (configured / "mitoleaf").exists()
    assert mitoleaf.table_path(fasta) == path
    assert api.data.check(DataCheckParams(dataset="mitoleaf", ref=fasta)).exit_code == 0
    listing = api.data.list(DataListParams(ref=fasta))
    row = next(r for r in listing.details["datasets"] if r["id"] == "mitoleaf")
    assert row["installed"] is True
    status = api.data.status(DataStatusParams(ref=fasta))
    assert status.details["mitoleaf"]["file"] == str(path)
    assert status.details["mitoleaf"]["installed"] is True
    api.data.remove(DataRemoveParams(dataset="mitoleaf", ref=fasta))
    assert not path.exists()
    assert not (configured / "mitoleaf").exists()


@pytest.mark.parametrize("installed", [False, True])
def test_mitoleaf_human_data_status(tmp_path, synthetic_table, installed):
    path = mitoleaf.table_path(tmp_path)
    if installed:
        path.parent.mkdir(parents=True)
        path.write_bytes(synthetic_table)
    code, stdout, stderr = run_cli_in_process(
        ["data", "status", "--ref", str(tmp_path)]
    )
    assert code == 0, stderr
    expected = f"installed ({path})" if installed else "missing"
    assert f"mitoLEAF Table S4: {expected}" in stdout


@pytest.mark.parametrize("existing", [False, True])
def test_mitoleaf_same_size_bad_transfer_is_never_published(
    tmp_path, monkeypatch, synthetic_table, existing
):
    path = mitoleaf.table_path(tmp_path)
    path.parent.mkdir(parents=True)
    previous = b"previous installation"
    if existing:
        path.write_bytes(previous)
    server = RangeServer(b"!" * len(synthetic_table))
    monkeypatch.setattr(mitoleaf, "URL", server.url)
    try:
        with bound(allow_downloads=True):
            with pytest.raises(WGSExtractError, match="Cannot download"):
                mitoleaf.ensure_table(tmp_path)
        assert server.gets() == [None]
    finally:
        server.close()
    if existing:
        assert path.read_bytes() == previous
    else:
        assert not path.exists()
    assert not Path(str(path) + ".partial").exists()


@pytest.mark.parametrize("interface", ["api", "cli"])
def test_mitoleaf_default_library_ignores_configured_external_fasta(
    tmp_path, monkeypatch, synthetic_table, interface
):
    library = tmp_path / "configured-library"
    library.mkdir()
    fasta = tmp_path / "external" / "reference.fa"
    fasta.parent.mkdir()
    fasta.write_text(">chr1\nA\n")
    config = tmp_path / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n"
        f"reference_fasta = {json.dumps(str(fasta))}\n"
    )

    def download(url, dest, **kwargs):
        Path(dest).write_bytes(synthetic_table)
        return True

    monkeypatch.setattr(mitoleaf, "download_file", download)

    def invoke(operation):
        if interface == "cli":
            args = ["--config", str(config), "--json", "data", operation]
            if operation not in ("list", "status"):
                args.append("mitoleaf")
            code, stdout, stderr = run_cli_in_process(args)
            assert code == 0, stderr
            return json.loads(stdout)["details"]
        function, params = {
            "get": (api.data.get, DataGetParams(dataset="mitoleaf")),
            "check": (api.data.check, DataCheckParams(dataset="mitoleaf")),
            "remove": (api.data.remove, DataRemoveParams(dataset="mitoleaf")),
            "list": (api.data.list, DataListParams()),
            "status": (api.data.status, DataStatusParams()),
        }[operation]
        result = function(params)
        assert result.exit_code == 0
        return result.details

    with api.scoped_config(config):
        invoke("get")
        path = library / "mitoleaf" / mitoleaf.VERSION / mitoleaf.FILENAME
        assert path.read_bytes() == synthetic_table
        assert not (fasta.parent / "mitoleaf").exists()
        assert invoke("check")["status"] == "verified"
        listing = invoke("list")
        assert listing["library"] == str(library)
        row = next(r for r in listing["datasets"] if r["id"] == "mitoleaf")
        assert row["installed"] is True
        status = invoke("status")
        assert status["referenceLibrary"]["path"] == str(library)
        assert status["mitoleaf"]["file"] == str(path)
        assert status["mitoleaf"]["installed"] is True
        invoke("remove")
        assert not path.exists()
        assert not (fasta.parent / "mitoleaf").exists()
        assert invoke("status")["mitoleaf"]["installed"] is False


def _write_table_s4(path, rows, haplotype_header="Haplotype"):
    """A minimal single-sheet xlsx with Table S4's title and header rows."""
    import zipfile
    from xml.sax.saxutils import escape

    texts = ["Table S4.", "NCBI Accesion Nr.", "Haplogroup", haplotype_header]
    sheet_rows = ['<row><c r="A1" t="s"><v>0</v></c></row>']
    sheet_rows.append(
        '<row><c r="A2" t="s"><v>1</v></c><c r="B2" t="s"><v>2</v></c>'
        '<c r="C2" t="s"><v>3</v></c></row>'
    )
    for number, row in enumerate(rows, 3):
        cells = []
        for column, text in zip("ABC", row, strict=True):
            texts.append(text)
            cells.append(f'<c r="{column}{number}" t="s"><v>{len(texts) - 1}</v></c>')
        sheet_rows.append(f"<row>{''.join(cells)}</row>")
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "xl/sharedStrings.xml",
            f"<sst {ns}>"
            + "".join(f"<si><t>{escape(t)}</t></si>" for t in texts)
            + "</sst>",
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            f"<worksheet {ns}><sheetData>{''.join(sheet_rows)}</sheetData></worksheet>",
        )


def test_read_records_keeps_uncalled_positions_and_reports_skips(tmp_path) -> None:
    from wgsextract_cli.core.mt_variant_normalization import normalize_notation

    table = tmp_path / "s4.xlsx"
    _write_table_s4(
        table,
        [
            ("AB000001.1", "H1", "73G 3107del 16519N 16520N 5752del"),
            ("AB000002.1", "H2", "73G 16189Y 152r"),
            ("AB000003.1", "H3", "303del 309del"),
            ("AB000004.1", "H4", "309.1C 309.2N 3105.1M 3571.1CY"),
        ],
    )
    result = mitoleaf.read_records(table)
    first, iupac, unknown_insertion = result.records
    assert first.accession == "AB000001.1"
    assert first.haplogroup == "H1"
    assert first.variants == normalize_notation(["73G", "5747del"])
    assert first.uncalled_positions == {16519, 16520}
    assert iupac.variants == normalize_notation(["73G"])
    assert iupac.uncalled_positions == {16189, 152}
    assert unknown_insertion.variants == ()
    assert unknown_insertion.uncalled_positions == {309, 3105, 3571}
    assert [(s.accession, s.reason) for s in result.skipped_records] == [
        ("AB000003.1", "Overlapping mtDNA notation requires haplotype alignment"),
    ]


@pytest.mark.parametrize("haplotype", ["73G 309.1N 309.2C", "73G 309.1C 309.2N 309.3C"])
def test_parse_record_drops_every_insertion_at_an_unknown_insertion_anchor(
    haplotype: str,
) -> None:
    from wgsextract_cli.core.mt_variant_normalization import normalize_notation

    parsed = mitoleaf.parse_record("AB000005.1", "H5", haplotype)
    assert parsed.variants == normalize_notation(["73G"])
    assert parsed.uncalled_positions == {309}


def test_read_records_rejects_unexpected_columns(tmp_path) -> None:
    table = tmp_path / "s4.xlsx"
    _write_table_s4(table, [], haplotype_header="Sequence")
    with pytest.raises(WGSExtractError, match="expected columns"):
        mitoleaf.read_records(table)


@pytest.mark.parametrize("tree_file", [False, True])
def test_missing_analysis_data_names_unverified_mitoleaf_for_closest(
    tmp_path, monkeypatch, synthetic_table, tree_file
):
    from wgsextract_cli.api._specs.lineage import LineageMtParams
    from wgsextract_cli.core import haplogrep_trees
    from wgsextract_cli.server import preflight_analysis_data as preflight

    # HaploGrep trees (or the custom tree file) are installed; only the
    # mitoLEAF table is in question. Preflight checks tree files by size.
    monkeypatch.setattr(
        haplogrep_trees, "reference_library_for", lambda ref: str(tmp_path)
    )
    monkeypatch.setattr(haplogrep_trees, "file_tree", lambda path: None)
    for tid in haplogrep_trees.selected_tree_ids(None):
        installed = haplogrep_trees.tree_location(tid, str(tmp_path))
        files = haplogrep_trees.MANIFEST["trees"][installed.id]["files"]
        for name, meta in files.items():
            (installed.path.parent / name).parent.mkdir(parents=True, exist_ok=True)
            with open(installed.path.parent / name, "wb") as handle:
                handle.truncate(meta["size"])
    tree = {"tree_file": tmp_path / "tree.yaml"} if tree_file else {}
    params = LineageMtParams(input=tmp_path / "s.bam", closest=10, **tree)

    without = LineageMtParams(input=tmp_path / "s.bam", **tree)
    assert preflight.missing_analysis_data(without, None) == []
    (missing,) = preflight.missing_analysis_data(params, None)
    assert missing.urls == (mitoleaf.URL,)
    assert missing.download_target() == {
        "kind": "analysis",
        "id": "lineage/mt",
        "label": "mitoLEAF Table S4",
    }
    table = mitoleaf.table_path(tmp_path)
    table.parent.mkdir(parents=True)
    table.write_bytes(b"x" * len(synthetic_table))
    assert len(preflight.missing_analysis_data(params, None)) == 1
    table.write_bytes(synthetic_table)
    assert preflight.missing_analysis_data(params, None) == []
