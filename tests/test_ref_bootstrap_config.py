import json
import runpy
import sys
import threading
from pathlib import Path

from tests.bootstrap_fixtures import (
    fake_bootstrap_downloads as fake_bootstrap_downloads,
)
from tests.http_server import serving
from wgsextract_cli import api
from wgsextract_cli.core import config, constants
from wgsextract_cli.core.ref_library import processing as reference_processing


def _bootstrap(path: str, *, cancel_event=None) -> bool:
    """The archive's download is tested elsewhere; it leaves the library."""
    Path(path).mkdir(parents=True, exist_ok=True)
    return True


def test_1213_cancelled_bootstrap_does_not_retry(tmp_path, monkeypatch):
    path = "bootstrap.tar.gz"
    started, release = threading.Event(), threading.Event()
    cancel = api.CancelToken()
    reflib = tmp_path / "library"
    result = []

    def download():
        result.append(
            api.data.get(
                api.DataGetParams(dataset="bootstrap", ref=reflib),
                cancel=cancel,
                check=False,
            )
        )

    with serving(files={path: b"a" * (1 << 20)}) as server:
        monkeypatch.setattr(constants, "BOOTSTRAP_URL", server.url_for(path))
        server.body_pauses[path] = (1 << 18, started, release)
        worker = threading.Thread(target=download, daemon=True)
        worker.start()
        try:
            assert started.wait(5), "the bootstrap request never reached the server"
            cancel.cancel()
            worker.join(2)
            assert not worker.is_alive(), "cancelled bootstrap did not return promptly"
            assert result[0].exit_code == 130
            assert server.get_paths == [path]
            assert not (reflib / constants.BOOTSTRAP_FILENAME).exists()
        finally:
            release.set()
            worker.join(5)


def test_bootstrap_saves_reference_library_only_when_opted_in(
    tmp_path, monkeypatch, fake_bootstrap_downloads
):
    config_path = tmp_path / "config.toml"
    reflib = tmp_path / "reference"

    monkeypatch.setattr(config, "get_config_path", lambda: config_path)
    config.settings.clear()
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", _bootstrap
    )

    api.data.get(api.DataGetParams(dataset="bootstrap", ref=reflib))

    assert not config_path.exists()
    config.reload_settings()
    assert "reference_library" not in config.settings

    api.data.get(api.DataGetParams(dataset="bootstrap", ref=reflib, save_config=True))

    config.reload_settings()
    assert config.settings["reference_library"] == str(reflib)


def test_bootstrap_keeps_existing_reference_library(
    tmp_path, monkeypatch, fake_bootstrap_downloads
):
    config_path = tmp_path / "config.toml"
    existing_reflib = tmp_path / "existing-reference"
    requested_reflib = tmp_path / "requested-reference"

    monkeypatch.setattr(config, "get_config_path", lambda: config_path)
    config.settings.clear()
    config.save_config({"reference_library": str(existing_reflib)})
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", _bootstrap
    )

    api.data.get(api.DataGetParams(dataset="bootstrap", ref=requested_reflib))

    config.reload_settings()
    assert config.settings["reference_library"] == str(existing_reflib)


def test_2194_bootstrap_under_server_job_never_saves_config(
    tmp_path, monkeypatch, fake_bootstrap_downloads
):
    from wgsextract_cli.core import execution_context

    config_path = tmp_path / "config.toml"
    reflib = tmp_path / "reference"

    monkeypatch.setattr(config, "get_config_path", lambda: config_path)
    config.settings.clear()
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", _bootstrap
    )

    with execution_context.bound(server_job=True):
        api.data.get(
            api.DataGetParams(dataset="bootstrap", ref=reflib, save_config=True)
        )

    assert not config_path.exists()


def test_1087_gui_bootstrap_uses_library_not_last_selected_fasta(
    tmp_path, monkeypatch, fake_bootstrap_downloads
):
    workspace = tmp_path / "users"
    workspace.mkdir()
    library = tmp_path / "selected-library"
    fasta = tmp_path / "external-fasta" / "genome.fa"
    fasta.parent.mkdir()
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    (workspace / "config.toml").write_text(
        f"reference_library = {json.dumps(str(library))}\n"
        f"reference_fasta = {json.dumps(str(fasta))}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WGSEXTRACT_GUI_USERS_WORKSPACE", str(workspace))
    monkeypatch.delenv("WGSEXTRACT_GUI_CONFIG_PATH", raising=False)
    monkeypatch.setattr(sys, "argv", ["bootstrap_reference_library.py"])

    def download(folder, *, cancel_event=None):
        destination = Path(folder)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "bootstrap.txt").write_text("downloaded", encoding="utf-8")
        return True

    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", download
    )
    helper = (
        Path(__file__).resolve().parents[1]
        / "gui/examples/WGSExtract/scripts/bootstrap_reference_library.py"
    )
    runpy.run_path(str(helper), run_name="__main__")

    assert (library / "bootstrap.txt").read_text(encoding="utf-8") == "downloaded"
    assert list(fasta.parent.iterdir()) == [fasta]


def test_download_bootstrap_normalizes_existing_assets_and_installs_ploidy(
    tmp_path, monkeypatch
):
    reflib = tmp_path / "reference"
    nested_ref = reflib / "reference" / "ref"
    nested_ref.mkdir(parents=True)
    (nested_ref / "All_SNPs_hg19_ref.tab.gz").write_text("snps\n", encoding="utf-8")
    (nested_ref / ".DS_Store").write_text("metadata\n", encoding="utf-8")
    (reflib / f".bootstrap-{constants.BOOTSTRAP_VERSION}").write_text(
        constants.BOOTSTRAP_SHA256 + "\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        reference_processing,
        "run_command",
        lambda *_args, **_kwargs: type("Result", (), {"stdout": "* * * M 2\n"})(),
    )

    assert reference_processing.download_bootstrap(str(reflib))
    assert (reflib / "ref" / "All_SNPs_hg19_ref.tab.gz").is_file()
    assert not (reflib / "ref" / ".DS_Store").exists()
    assert (reflib / "ploidy_hg19.txt").is_file()
    assert (reflib / "ploidy_hg38.txt").is_file()


def test_bootstrap_upgrade_preserves_non_template_files_and_refuses_symlinks(tmp_path):
    lib = tmp_path / "lib"
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "keep.txt"
    outside_file.write_bytes(b"outside-secret\n")

    # User-customized file outside microarray/raw_file_templates/ must not be overwritten.
    custom = lib / "genomes/custom.txt"
    custom.parent.mkdir(parents=True)
    custom.write_bytes(b"user-version\n")

    # Symlinked directory inside microarray/raw_file_templates/ must never be traversed.
    (lib / "microarray/raw_file_templates").mkdir(parents=True)
    (lib / "microarray/raw_file_templates/body").symlink_to(outside)

    staged_custom = lib / "reference/genomes/custom.txt"
    staged_custom.parent.mkdir(parents=True)
    staged_custom.write_bytes(b"tarball-version\n")
    staged_tmpl = lib / "reference/microarray/raw_file_templates/body/keep.txt"
    staged_tmpl.parent.mkdir(parents=True)
    staged_tmpl.write_bytes(b"overwrite-attempt\n")

    reference_processing.normalize_bootstrap_layout(str(lib))

    assert custom.read_bytes() == b"user-version\n"
    assert outside_file.read_bytes() == b"outside-secret\n"


def test_2194_bootstrap_server_and_runtime_refuse_symlinked_ploidy_and_layout(
    tmp_path: Path,
) -> None:
    import pytest

    from tests.server_helpers import _serve
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.utils import WGSExtractError
    from wgsextract_cli.server.path_guard import PathGuard, RequestError

    library = tmp_path / "library"
    outside = tmp_path / "outside"
    library.mkdir()
    outside.mkdir()
    old_ploidy_text = reference_processing._OLD_PLOIDY_TEMPLATES["GRCh38"]
    external_ploidy = outside / "old_ploidy.txt"
    external_ploidy.write_text(old_ploidy_text, encoding="utf-8")
    (library / "ploidy_hg38.txt").symlink_to(external_ploidy)

    with pytest.raises(RequestError) as refused:
        PathGuard([library]).check(api.DataGetParams(dataset="bootstrap", ref=library))
    assert refused.value.code == "path_not_allowed"

    config_path = config.get_config_path()
    with config_path.open("a", encoding="utf-8") as handle:
        handle.write(f'\nreference_library = "{library.as_posix()}"\n')
    config.reload_settings()

    with _serve(tmp_path, [library], network="off") as client:
        status, error = client.request(
            "POST", "/data/downloads", {"kind": "resource", "id": "bootstrap"}
        )
        assert (status, error["error"]["code"]) == (403, "path_not_allowed")

        status, error = client.request(
            "POST",
            "/ops/data/get",
            {"dataset": "bootstrap", "ref": str(library)},
        )
        assert (status, error["error"]["code"]) == (403, "path_not_allowed")

    with read_scope.limited_to_folders([library]):
        with pytest.raises(WGSExtractError, match="outside the allowed folders"):
            reference_processing.install_ploidy_files(str(library))
        with pytest.raises(WGSExtractError, match="outside the allowed folders"):
            reference_processing.download_bootstrap(str(library))
    assert external_ploidy.read_text(encoding="utf-8") == old_ploidy_text

    # Symlinked normalization folder and symlinked merge destination outside scope.
    (library / "ploidy_hg38.txt").unlink()
    (library / "reference").symlink_to(outside, target_is_directory=True)
    with pytest.raises(RequestError) as refused:
        PathGuard([library]).check(api.DataGetParams(dataset="bootstrap", ref=library))
    assert refused.value.code == "path_not_allowed"
    with read_scope.limited_to_folders([library]):
        with pytest.raises(WGSExtractError, match="outside the allowed folders"):
            reference_processing.normalize_bootstrap_layout(str(library))

    (library / "reference").unlink()
    staged = library / "reference" / "nested.txt"
    staged.parent.mkdir(parents=True)
    staged.write_text("new\n", encoding="utf-8")
    secret = outside / "secret.txt"
    secret.write_text("keep\n", encoding="utf-8")
    (library / "nested.txt").symlink_to(secret)
    with pytest.raises(RequestError) as refused:
        PathGuard([library]).check(api.DataGetParams(dataset="bootstrap", ref=library))
    assert refused.value.code == "path_not_allowed"
    with read_scope.limited_to_folders([library]):
        with pytest.raises(WGSExtractError, match="outside the allowed folders"):
            reference_processing.normalize_bootstrap_layout(str(library))
    assert secret.read_text(encoding="utf-8") == "keep\n"


def test_2194_extract_archive_rejects_symlinked_partial_files(tmp_path: Path) -> None:
    import io
    import tarfile

    import pytest

    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.utils import WGSExtractError

    library = tmp_path / "library"
    staged = library / "staged"
    outside = tmp_path / "outside"
    staged.mkdir(parents=True)
    outside.mkdir(parents=True)
    secret = outside / "secret.txt"
    secret.write_bytes(b"original-secret")

    # reference/ points to an in-library staging dir containing a symlinked .partial outside scope.
    (library / "reference").symlink_to(staged, target_is_directory=True)
    partial_link = staged / "chm13v2-grch38.chain.partial"
    partial_link.symlink_to(secret)

    archive = library / "bootstrap.tar.gz"
    payload = b"chain-contents\n"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("reference/chm13v2-grch38.chain")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    with read_scope.limited_to_folders([library]):
        with pytest.raises(WGSExtractError, match="Unsafe extraction partial path"):
            reference_processing.extract_archive_keep_existing(
                str(archive), str(library)
            )
    assert secret.read_bytes() == b"original-secret"
    assert partial_link.is_symlink()

    # In-library symlinked .partial is also rejected without overwriting its target.
    partial_link.unlink()
    local_target = library / "local.txt"
    local_target.write_bytes(b"local-original")
    partial_link.symlink_to(local_target)
    with pytest.raises(WGSExtractError, match="Unsafe extraction partial path"):
        reference_processing.extract_archive_keep_existing(str(archive), str(library))
    assert local_target.read_bytes() == b"local-original"
