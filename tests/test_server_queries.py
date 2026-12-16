"""Reference-library and dependency queries exposed by the server."""

import contextlib
import json
import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli import api
from wgsextract_cli.core import config
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.ref_library.removal import genome_removal_token, remove_genome
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.main import main
from wgsextract_cli.server.operation_specs import find_spec as find
from wgsextract_cli.server.path_guard import RequestError, params_from_json

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


def _write_indexed_bgzf_fasta(fasta: Path, content: bytes) -> None:
    pysam = _get_pysam()
    if pysam is not None:
        raw = fasta.with_suffix("")
        raw.write_bytes(content)
        try:
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.tabix_compress(str(raw), str(fasta), force=True)
                    pysam.faidx(str(fasta))
                finally:
                    pysam.set_verbosity(prev)
        finally:
            raw.unlink(missing_ok=True)
        return
    from wgsextract_cli.core.tool_commands import _tool_command_parts

    bgzip_cmd = _tool_command_parts(get_tool_path("bgzip") or "bgzip")
    samtools_cmd = _tool_command_parts(get_tool_path("samtools") or "samtools")
    with fasta.open("wb") as target:
        subprocess.run([*bgzip_cmd, "-c"], input=content, stdout=target, check=True)
    run_command([*samtools_cmd, "faidx", str(fasta)])


@pytest.fixture(scope="module")
def _queries_shared_root(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, Path]:
    shared_root = tmp_path_factory.mktemp("server_queries_daemon")
    allowed_root = shared_root / "allowed"
    allowed_root.mkdir()
    shared_config = shared_root / "config.toml"
    shared_config.write_text("", encoding="utf-8")
    return allowed_root, shared_root, shared_config


@pytest.fixture(scope="module")
def _queries_ro_daemon(
    _queries_shared_root: tuple[Path, Path, Path],
) -> Iterator[tuple[Client, Path, Path, Path]]:
    """Module-scoped native non-destructive ``wgsextractd``."""
    allowed_root, shared_root, shared_config = _queries_shared_root
    state_ro = shared_root / "state_ro"
    state_ro.mkdir()
    with contextlib.ExitStack() as stack:
        with config.scoped_config(shared_config):
            server = stack.enter_context(
                _serve(state_ro, [allowed_root], max_jobs=2, allow_destructive=False)
            )
        yield server, allowed_root, shared_root, shared_config


@pytest.fixture(scope="module")
def _queries_rw_daemon(
    _queries_shared_root: tuple[Path, Path, Path],
) -> Iterator[tuple[Client, Path, Path, Path]]:
    """Module-scoped native destructive ``wgsextractd``."""
    allowed_root, shared_root, shared_config = _queries_shared_root
    state_rw = shared_root / "state_rw"
    state_rw.mkdir()
    with contextlib.ExitStack() as stack:
        with config.scoped_config(shared_config):
            destructive = stack.enter_context(
                _serve(state_rw, [allowed_root], max_jobs=2, allow_destructive=True)
            )
        yield destructive, allowed_root, shared_root, shared_config


@contextlib.contextmanager
def _daemon_case(
    daemon: tuple[Client, Path, Path, Path],
) -> Iterator[tuple[Client, Path, Path, Path]]:
    server, allowed_root, shared_root, shared_config = daemon
    case_dir = allowed_root / f"case_{uuid4().hex}"
    with contextlib.ExitStack() as stack:
        case_dir.mkdir()

        def _remove_case_dir() -> None:
            try:
                shutil.rmtree(case_dir)
            except FileNotFoundError:
                pass

        stack.callback(_remove_case_dir)
        stack.callback(shared_config.write_text, "", encoding="utf-8")
        case_work = case_dir / "work"
        case_work.mkdir()
        shared_config.write_text("", encoding="utf-8")
        yield server, case_work, shared_root, shared_config


@pytest.mark.xdist_group("server_queries_ro_daemon")
def test_ref_library_list_is_a_query_with_the_listing_as_details(
    _queries_ro_daemon: tuple[Client, Path, Path, Path],
) -> None:
    with _daemon_case(_queries_ro_daemon) as (client, case_work, _, _):
        (case_work / "genomes").mkdir()
        (case_work / "genomes" / "hs38.fa.gz").write_bytes(b"x")
        _, ops = client.request("GET", "/ops")
        assert {op["op"]: op["kind"] for op in ops["ops"]}["ref/library-list"] == (
            "query"
        )

        status, job = client.request(
            "POST", "/ops/ref/library-list", {"ref": str(case_work)}
        )
        assert status == 202, job
        client.events(job["id"])
        _, job = client.request("GET", f"/jobs/{job['id']}")
        assert job["status"] == "succeeded", job
        details = job["result"]["details"]
        assert details["library"] == str(case_work)
        assert {g["code"]: g["status"] for g in details["genomes"]}["hs38"] == (
            "unindexed"
        )
        assert details["genomes_dir"] == str(case_work / "genomes")
        assert {g["code"]: g["size_bytes"] for g in details["genomes"]}["hs38"] == 1


def test_read_only_library_list_cannot_look_up_download_sizes():
    # #825: remote_sizes writes the library's size cache, so read-only MCP
    # refuses it.
    op = find("ref/library-list")
    assert "remote_sizes" not in op.schema(read_only=True)["properties"]
    with pytest.raises(RequestError) as refused:
        params_from_json(op, {"remote_sizes": True}, read_only=True)
    assert refused.value.code == "read_only"


@pytest.mark.xdist_group("server_queries_ro_daemon")
def test_1999_reference_inventory_distinguishes_local_indexes_and_partials(
    _queries_ro_daemon: tuple[Client, Path, Path, Path],
) -> None:
    with _daemon_case(_queries_ro_daemon) as (
        client,
        case_work,
        _,
        shared_config,
    ):
        genomes = case_work / "genomes"
        genomes.mkdir()
        fasta = genomes / "hs38.fa.gz"
        _write_indexed_bgzf_fasta(fasta, b">chr1\nACGTACGT\n")
        bwa_mem2_index = Path(f"{fasta}.0123")
        bwa_mem2_index.write_bytes(b"index")
        manifest_path(fasta).write_text("{}", encoding="utf-8")
        (genomes / "hs37d5.fa.gz.partial").write_bytes(b"partial")
        (case_work / "clinvar_hg38.vcf.gz").write_bytes(b"not yet indexed")
        shared_config.write_text(
            f"reference_fasta = {json.dumps(str(fasta))}\n", encoding="utf-8"
        )

        params = {"ref": str(case_work), "network": "off"}
        with build_lock(f"{fasta}.bwa-index.lock"):
            status, job = client.request(
                "POST", "/ops/ref/status?wait=30", {**params, "inventory_only": True}
            )
        assert (status, job["status"]) == (200, "succeeded"), job
        details = job["result"]["details"]
        installed = next(row for row in details["genomes"] if row["name"] == fasta.name)
        assert (
            installed["configured"] and installed["faiIndex"] and installed["gziIndex"]
        )
        assert installed["indexing"] is True
        clinvar = details["annotations"]["clinvar"]["hg38"]
        assert clinvar["file"] and not clinvar["installed"]
        status, job = client.request("POST", "/ops/ref/library-list?wait=30", params)
        assert (status, job["status"]) == (200, "succeeded"), job
        rows = {
            row["code"]: row["status"] for row in job["result"]["details"]["genomes"]
        }
        assert (rows["hs38"], rows["hs37d5"], rows["hs38d1"]) == (
            "installed",
            "incomplete",
            "missing",
        )
        row = next(
            row for row in job["result"]["details"]["genomes"] if row["code"] == "hs38"
        )
        files = [fasta, bwa_mem2_index, Path(f"{fasta}.fai"), Path(f"{fasta}.gzi")]
        assert row["size_bytes"] == sum(path.stat().st_size for path in files)
        files[-1].unlink()
        _, job = client.request("POST", "/ops/ref/library-list?wait=30", params)
        row = next(
            row for row in job["result"]["details"]["genomes"] if row["code"] == "hs38"
        )
        assert row["status"] == "unindexed"


def test_1999_reference_removal_protects_the_configured_dictionary(
    tmp_path: Path, work: Path
) -> None:
    folder = work / "genomes"
    folder.mkdir()
    fasta, index = folder / "hs38.fa.gz", folder / "hs38.fa.gz.fai"
    configured, dictionary = folder / "HS38.fa", folder / "hs38.dict"
    fasta.write_bytes(b"catalog reference")
    index.write_bytes(b"index")
    configured.write_bytes(b"configured FASTA")
    dictionary.write_bytes(b"shared dictionary")
    active_dict = folder / "HS38.dict"
    if not active_dict.exists():
        active_dict.hardlink_to(dictionary)
    config = get_config_path()
    original = config.read_text(encoding="utf-8")
    config.write_text(
        original + f"\nreference_fasta = {json.dumps(str(configured))}\n",
        encoding="utf-8",
    )
    reload_settings()

    with pytest.raises(api.CommandFailed, match="reference_fasta"):
        api.ref.library_delete(
            api.ref.RefLibraryDeleteParams(ref=str(work), genome="hs38")
        )
    assert fasta.is_file() and index.is_file() and dictionary.is_file()
    config.write_text(original, encoding="utf-8")
    reload_settings()
    result = api.ref.library_delete(
        api.ref.RefLibraryDeleteParams(ref=str(work), genome="hs38")
    )
    assert result.status == "ok"
    assert not fasta.exists() and not index.exists() and not dictionary.exists()
    assert configured.is_file()


@pytest.mark.xdist_group("server_queries_rw_daemon")
def test_1999_reference_confirmation_cannot_follow_a_changed_genomes_folder(
    _queries_rw_daemon: tuple[Client, Path, Path, Path],
) -> None:
    with _daemon_case(_queries_rw_daemon) as (
        destructive,
        case_work,
        _,
        shared_config,
    ):
        old, new = case_work / "old-genomes", case_work / "new-genomes"
        for folder in (old, new):
            folder.mkdir()
            (folder / "hs38.fa.gz").write_bytes(folder.name.encode())

        def select(folder: Path) -> None:
            shared_config.write_text(
                f"reference_genome_library = {json.dumps(str(folder))}\n",
                encoding="utf-8",
            )

        select(old)
        status, listed = destructive.request(
            "POST", "/ops/ref/library-list?wait=30", {"ref": str(case_work)}
        )
        assert (status, listed["status"]) == (200, "succeeded"), listed
        token = next(
            row["removal_token"]
            for row in listed["result"]["details"]["genomes"]
            if row["code"] == "hs38"
        )
        assert token
        select(new)
        with config.scoped_config(shared_config):
            with pytest.raises(api.CommandFailed, match="has changed"):
                api.ref.library_delete(
                    api.ref.RefLibraryDeleteParams(
                        ref=str(case_work), genome="hs38", expected=token
                    )
                )
        for folder in (old, new):
            assert (folder / "hs38.fa.gz").read_bytes() == folder.name.encode()


@pytest.mark.parametrize(
    "setting", ["reference_fasta", "reference_genome_library", "reference_library"]
)
def test_1999_reference_removal_rechecks_config_loaded_before_a_save(
    work: Path, setting: str
) -> None:
    genomes = work / "genomes"
    genomes.mkdir()
    fasta = genomes / "hs38.fa.gz"
    fasta.write_bytes(b"fixture")
    config = get_config_path()
    reload_settings()
    token = genome_removal_token(genomes, fasta.name)
    assert token
    alternate = work / "external"
    alternate.mkdir()
    target = fasta if setting == "reference_fasta" else alternate
    with config.open("a", encoding="utf-8") as file:
        file.write(f"\n{setting} = {json.dumps(str(target))}\n")
    with pytest.raises(UsageError, match="reference_fasta|entry has changed"):
        remove_genome(genomes, fasta.name, expected=token)
    assert fasta.is_file()


def test_1999_reference_removal_rejects_retargeted_library_symlink(work: Path) -> None:
    old, new, genomes = (work / name for name in ("old", "new", "genomes"))
    for folder in (old, new, genomes):
        folder.mkdir()
    link = work / "active"
    try:
        link.symlink_to(old, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Symlink creation unavailable: {error}")
    fasta = genomes / "hs38.fa.gz"
    fasta.write_bytes(b"fixture")
    with get_config_path().open("a", encoding="utf-8") as file:
        file.write(
            f"\nreference_library = {json.dumps(str(link))}\n"
            f"reference_genome_library = {json.dumps(str(genomes))}\n"
        )
    reload_settings()
    token = genome_removal_token(genomes, fasta.name, library=link)
    assert token
    link.unlink()
    link.symlink_to(new, target_is_directory=True)
    with pytest.raises(UsageError, match="entry has changed"):
        remove_genome(genomes, fasta.name, library=link, expected=token)
    assert fasta.is_file()


@pytest.mark.xdist_group("server_queries_ro_daemon")
def test_1999_catalog_is_readable_without_an_allowed_local_library(
    _queries_ro_daemon: tuple[Client, Path, Path, Path],
) -> None:
    with _daemon_case(_queries_ro_daemon) as (
        client,
        case_work,
        shared_root,
        shared_config,
    ):
        shared_config.write_text(
            f"reference_library = {json.dumps(str(case_work))}\n"
            f"reference_genome_library = {json.dumps(str(shared_root / 'offline-drive'))}\n",
            encoding="utf-8",
        )
        status, inventory = client.request(
            "POST", "/ops/ref/status?wait=30", {"inventory_only": True}
        )
        assert (status, inventory["status"]) == (200, "succeeded"), inventory
        details = inventory["result"]["details"]
        assert details["referenceLibrary"]["exists"] is True
        assert details["referenceGenomeLibrary"]["available"] is False
        status, catalog = client.request(
            "POST", "/ops/ref/library-list?wait=30", {"catalog_only": True}
        )
        assert (status, catalog["status"]) == (200, "succeeded"), catalog
        genomes = catalog["result"]["details"]["genomes"]
        assert any(g["code"] == "hs38" for g in genomes)
        assert all(
            g["status"] == "unknown" and g["removal_token"] is None for g in genomes
        )


def test_1999_reference_inventory_flags_take_no_values(
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["ref", "library", "--list", "--catalog-only", "--json"])
    catalog = json.loads(capsys.readouterr().out)["details"]["genomes"]
    assert any(genome["code"] == "hs38" for genome in catalog)
    assert all(genome["status"] == "unknown" for genome in catalog)

    main(["ref", "status", "--inventory-only", "--json"])
    inventory = json.loads(capsys.readouterr().out)["details"]
    assert "referenceLibrary" in inventory
    assert "referenceGenomeLibrary" in inventory


@pytest.mark.xdist_group("server_queries_ro_daemon")
def test_1999_offline_annotations_do_not_hide_the_local_genome_library(
    _queries_ro_daemon: tuple[Client, Path, Path, Path],
) -> None:
    with _daemon_case(_queries_ro_daemon) as (
        client,
        case_work,
        _,
        shared_config,
    ):
        fasta = case_work / "hs38.fa.gz"
        fasta.write_bytes(b"local genome")
        shared_config.write_text(
            f"reference_library = {json.dumps(str(case_work / 'offline-drive'))}\n"
            f"reference_genome_library = {json.dumps(str(case_work))}\n",
            encoding="utf-8",
        )
        status, inventory = client.request(
            "POST", "/ops/ref/status?wait=30", {"inventory_only": True}
        )
        assert (status, inventory["status"]) == (200, "succeeded"), inventory
        details = inventory["result"]["details"]
        assert details["referenceLibrary"]["exists"] is False
        assert details["referenceGenomeLibrary"]["available"] is True
        assert details["annotations"] == {}
        assert [row["name"] for row in details["genomes"]] == [fasta.name]


@pytest.mark.xdist_group("server_queries_rw_daemon")
def test_1999_guarded_reference_removal_requires_destructive_opt_in_and_deletes_when_allowed(
    _queries_ro_daemon: tuple[Client, Path, Path, Path],
    _queries_rw_daemon: tuple[Client, Path, Path, Path],
) -> None:
    server = _queries_ro_daemon[0]
    with _daemon_case(_queries_rw_daemon) as (destructive, case_work, _, _):
        folder = case_work / "genomes"
        folder.mkdir()
        fasta = folder / "hs38.fa.gz"
        fasta.write_bytes(b"catalog reference")
        params = {"ref": str(case_work), "genome": "hs38"}
        status, body = server.request("POST", "/ops/ref/library-delete", params)
        assert (status, body["error"]["code"]) == (403, "destructive"), body
        assert fasta.is_file()
        status, body = destructive.request(
            "POST", "/ops/ref/library-delete?wait=30", params
        )
        assert (status, body["status"]) == (200, "succeeded"), body
        assert not fasta.exists()


def test_ref_library_requests_must_name_a_genome():
    # PR #458 review: a request without `install` was accepted as a job.
    with pytest.raises(RequestError, match="ref library --list") as refused:
        params_from_json(find("ref/library"), {})
    assert refused.value.code == "usage"


@pytest.mark.xdist_group("server_queries_ro_daemon")
def test_deps_check_answers_with_the_tool_path(
    _queries_ro_daemon: tuple[Client, Path, Path, Path],
) -> None:
    with _daemon_case(_queries_ro_daemon) as (client, _, _, _):
        status, body = client.request(
            "POST", "/ops/tools/check?wait=60", {"tool": "samtools"}
        )
        assert (status, body["status"]) == (200, "succeeded"), body
        assert body["kind"] == "query"
        assert Path(body["result"]["details"]["path"]).name.startswith("samtools")
