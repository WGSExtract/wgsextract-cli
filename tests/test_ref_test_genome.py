"""#825: `library examples list|get|remove --test-genome` handles the test genome, as
the app's Datasets page did with its own script."""

import functools
import hashlib
import io
import json
import os
import stat
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.http_server import RangeServer, serving
from tests.vcf_pipeline_helpers import install_cached_build_parser
from wgsextract_cli.core import mini_genome
from wgsextract_cli.main import main

_MODULE_HTTP_SERVER: RangeServer | None = None
_PUBLISHED_SEQ = 0

FILES = {
    "bam": "S.bam",
    "vcf": "S.vcf.gz",
    "fastq_r1": "S_R1.fastq.gz",
    "fastq_r2": "S_R2.fastq.gz",
    "ref": "mini.fa.gz",
}


@functools.lru_cache(maxsize=4)
def _dataset_zip(unsafe: str = "") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zipped:
        zipped.writestr("hg19-mini/manifest.json", json.dumps({"files": FILES}))
        for name in FILES.values():
            zipped.writestr(f"hg19-mini/{name}", name)
        if unsafe == "outside":
            zipped.writestr("../evil", "x")
        elif unsafe == "link":
            link = zipfile.ZipInfo("hg19-mini/link")
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            zipped.writestr(link, "/etc/passwd")
    return buffer.getvalue()


@pytest.fixture(scope="module", autouse=True)
def _shared_http_server() -> Iterator[RangeServer]:
    """Reuse one loopback RangeServer across the module instead of starting
    and shutting down a fresh HTTP server thread for every test."""
    global _MODULE_HTTP_SERVER
    with serving(data=None, files={}) as http:
        _MODULE_HTTP_SERVER = http
        try:
            yield http
        finally:
            _MODULE_HTTP_SERVER = None


@pytest.fixture(autouse=True)
def _reuse_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)


@contextmanager
def _published(monkeypatch, data: bytes) -> Iterator[RangeServer]:
    """``data`` served locally as the test genome's release asset."""
    global _PUBLISHED_SEQ
    sha256 = hashlib.sha256(data).hexdigest()
    http = _MODULE_HTTP_SERVER
    if http is None:
        with serving(data=None, files={"mini.zip": data}) as local_http:
            monkeypatch.setattr(mini_genome, "URL", local_http.url_for("mini.zip"))
            monkeypatch.setattr(mini_genome, "SHA256", sha256)
            yield local_http
        return

    _PUBLISHED_SEQ += 1
    filename = f"mini-{_PUBLISHED_SEQ}.zip"
    http.files[filename] = data
    http.requests.clear()
    http.raw_requests.clear()
    http.paths.clear()
    http.get_paths.clear()
    monkeypatch.setattr(mini_genome, "URL", http.url_for(filename))
    monkeypatch.setattr(mini_genome, "SHA256", sha256)
    try:
        yield http
    finally:
        http.files.pop(filename, None)


@pytest.fixture
def published(monkeypatch):
    with _published(monkeypatch, _dataset_zip()) as http:
        yield http


def _run(capsys, datasets: Path, verb: str = "list") -> dict:
    try:
        main(["--json", "library", "examples", verb, "--test-genome",
              "--mygenomes-library", str(datasets)])  # fmt: skip
    except SystemExit:
        pass
    return json.loads(capsys.readouterr().out)


def _tree(root: Path) -> list[Path]:
    paths = sorted(
        p.relative_to(root)
        for p in root.rglob("*")
        if not p.name.startswith(".wgse_publish-")
    )
    return paths if paths != [Path(".downloads")] else []


def test_install_status_and_delete(tmp_path, published, capsys):
    datasets = tmp_path / "datasets"
    genome = datasets / mini_genome.DATASET_ID

    assert _run(capsys, datasets)["details"]["status"] == "missing"

    installed = _run(capsys, datasets, "get")
    assert installed["details"] == {
        "library": str(datasets),
        "installed": True,
        "status": "installed",
        "path": str(genome),
        "changed": True,
    }
    config = (genome / "genome-config.toml").read_text(encoding="utf-8")
    assert 'alignment = "S.bam"' in config and 'fastq_r2 = "S_R2.fastq.gz"' in config
    assert (genome / "S.vcf.gz").read_text(encoding="utf-8") == "S.vcf.gz"
    assert (datasets / ".downloads" / f"{mini_genome.DATASET_ID}.zip").is_file()

    # Complete: nothing is fetched again. A file gone: unpacked again from
    # the kept zip, without a download.
    assert _run(capsys, datasets, "get")["details"]["changed"] is False
    (genome / "S.bam").unlink()
    requests = len(published.requests)
    assert _run(capsys, datasets, "get")["details"]["changed"] is True
    assert (genome / "S.bam").is_file() and len(published.requests) == requests

    size = sum(p.stat().st_size for p in datasets.rglob("*") if p.is_file())
    deleted = _run(capsys, datasets, "remove")["details"]
    assert deleted["status"] == "missing" and deleted["bytes_freed"] == size
    assert _tree(datasets) == []
    assert _run(capsys, datasets, "remove")["details"]["deleted"] == []


def test_a_download_that_fails_its_hash_installs_nothing(
    tmp_path, published, monkeypatch, capsys
):
    monkeypatch.setattr(mini_genome, "SHA256", "0" * 64)
    datasets = tmp_path / "datasets"

    result = _run(capsys, datasets, "get")

    assert result["status"] == "failed" and "SHA-256" in result["error"]["message"]
    assert not (datasets / mini_genome.DATASET_ID).exists()
    assert not (datasets / ".downloads" / f"{mini_genome.DATASET_ID}.zip").exists()


@pytest.mark.parametrize(
    "plan_path",
    [
        "scripts/installlab/gui/wgsextract-plan.json",
        "gui/examples/WGSExtract/test-plans/fresh-install-default-hg19-test-genome.json",
    ],
    ids=["install-lab", "fresh-install"],
)
def test_issue_801_download_satisfies_app_required_output(
    tmp_path, published, capsys, plan_path
):
    datasets = tmp_path / "datasets"
    plan = json.loads(
        (Path(__file__).resolve().parents[1] / plan_path).read_text(encoding="utf-8")
    )
    download = next(
        step
        for step in plan["steps"]
        if step.get("actionID") == "test-dataset-download"
    )

    main(
        [
            "library",
            "examples",
            "get",
            "--test-genome",
            "--mygenomes-library",
            str(datasets),
        ]
    )

    output = capsys.readouterr().out
    assert all(text in output for text in download["requiredOutput"])
    assert (datasets / mini_genome.DATASET_ID / "S.bam").is_file()


def test_a_partial_download_is_incomplete_and_deleted(tmp_path, capsys):
    datasets = tmp_path / "datasets"
    partial = datasets / ".downloads" / f"{mini_genome.DATASET_ID}.zip.partial"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"half")

    assert _run(capsys, datasets)["details"]["status"] == "incomplete"
    assert _run(capsys, datasets, "remove")["details"]["deleted"] == [str(partial)]
    assert not datasets.joinpath(".downloads").exists()


def test_2009_a_manifest_entry_linked_outside_the_scope_counts_as_missing(
    tmp_path, published, capsys
):
    # #2009 review: following the link would reveal whether its target exists.
    from wgsextract_cli.core import read_scope

    datasets = tmp_path / "datasets"
    _run(capsys, datasets, "get")
    folder = mini_genome.folder(datasets)
    outside = tmp_path / "outside.bam"
    outside.write_text("x", encoding="utf-8")
    (folder / FILES["bam"]).unlink()
    (folder / FILES["bam"]).symlink_to(outside)
    with read_scope.limited_to_folders([datasets]):
        assert mini_genome.missing_files(folder) == [FILES["bam"]]
    assert mini_genome.missing_files(folder) == []


def test_delete_unlinks_a_linked_dataset_not_what_it_points_to(tmp_path, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "genome-config.toml").write_text("", encoding="utf-8")
    datasets = tmp_path / "datasets"
    datasets.mkdir()
    (datasets / mini_genome.DATASET_ID).symlink_to(elsewhere)

    _run(capsys, datasets, "remove")

    assert _tree(datasets) == [] and (elsewhere / "genome-config.toml").exists()


@pytest.mark.parametrize("unsafe", ["outside", "link"])
def test_issue_947_a_zip_with_an_unsafe_entry_installs_nothing(
    tmp_path, monkeypatch, capsys, unsafe
):
    datasets = tmp_path / "datasets"
    with _published(monkeypatch, _dataset_zip(unsafe)):
        result = _run(capsys, datasets, "get")

    assert "Unsafe dataset zip entry" in result["error"]["message"]
    zip_name = Path(".downloads") / f"{mini_genome.DATASET_ID}.zip"
    assert _tree(datasets) == [Path(".downloads"), zip_name]


@pytest.mark.parametrize("unsafe", ["outside", "link"])
def test_issue_960_refused_zip_can_be_deleted_and_replaced(
    tmp_path, monkeypatch, capsys, unsafe
):
    """Refusal keeps only the cached archive, with no open Windows handles."""
    datasets = tmp_path / "datasets"
    with _published(monkeypatch, _dataset_zip(unsafe)):
        refused = _run(capsys, datasets, "get")

    assert refused["status"] == "failed"
    assert _run(capsys, datasets)["details"]["status"] == "missing"
    assert _run(capsys, datasets, "remove")["details"]["deleted"] == [
        str(datasets / ".downloads" / f"{mini_genome.DATASET_ID}.zip")
    ]
    assert _tree(datasets) == []

    with _published(monkeypatch, _dataset_zip()):
        installed = _run(capsys, datasets, "get")

    assert installed["details"]["status"] == "installed"
    assert (datasets / mini_genome.DATASET_ID / "S.bam").read_text(
        encoding="utf-8"
    ) == "S.bam"


@pytest.mark.parametrize("verb", ["get", "remove"])
def test_3074_a_verb_without_a_target_is_a_usage_error(tmp_path, capsys, verb):
    with pytest.raises(SystemExit) as exit_info:
        main(["library", "examples", verb, "--mygenomes-library", str(tmp_path)])
    assert exit_info.value.code == 2
    assert "--test-genome" in capsys.readouterr().err
    assert os.listdir(tmp_path) == []


def test_3157_empty_manifest_entries_are_incomplete(tmp_path):
    (tmp_path / "manifest.json").write_text('{"files":{"bam":"","vcf":null}}')
    assert mini_genome.missing_files(tmp_path) == ["manifest.json"]
