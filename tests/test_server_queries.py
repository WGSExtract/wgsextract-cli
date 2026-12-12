"""Reference-library and dependency queries exposed by the server."""

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.server_fast_runtime import install_fast_server_workers
from tests.server_helpers import Client, _serve
from tests.server_helpers import client as client
from tests.server_helpers import work as work
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.file_lock import build_lock, shared_file_lock
from wgsextract_cli.core.ref_library.assets import genome_restart_dir
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.ref_library.removal import genome_removal_token, remove_genome
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.main import main
from wgsextract_cli.server.operations import RequestError, find, params_from_json


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    yield


def test_ref_library_list_is_a_query_with_the_listing_as_details(client, work):
    (work / "genomes").mkdir()
    (work / "genomes" / "hs38.fa.gz").write_bytes(b"x")
    _, ops = client.request("GET", "/ops")
    assert {op["op"]: op["kind"] for op in ops["ops"]}["ref/library-list"] == "query"

    status, job = client.request("POST", "/ops/ref/library-list", {"ref": str(work)})
    assert status == 202, job
    client.events(job["id"])
    _, job = client.request("GET", f"/jobs/{job['id']}")
    assert job["status"] == "succeeded", job
    details = job["result"]["details"]
    assert details["library"] == str(work)
    assert {g["code"]: g["status"] for g in details["genomes"]}["hs38"] == ("unindexed")
    assert details["genomes_dir"] == str(work / "genomes")
    assert {g["code"]: g["size_bytes"] for g in details["genomes"]}["hs38"] == 1


def test_read_only_library_list_cannot_look_up_download_sizes():
    # #825: remote_sizes writes the library's size cache, so read-only MCP
    # refuses it.
    op = find("ref/library-list")
    assert "remote_sizes" not in op.schema(read_only=True)["properties"]
    with pytest.raises(RequestError) as refused:
        params_from_json(op, {"remote_sizes": True}, read_only=True)
    assert refused.value.code == "read_only"


def test_1999_reference_inventory_distinguishes_local_indexes_and_partials(
    client: Client, work: Path
) -> None:
    genomes = work / "genomes"
    genomes.mkdir()
    fasta = genomes / "hs38.fa.gz"
    with fasta.open("wb") as target:
        subprocess.run(
            ["bgzip", "-c"], input=b">chr1\nACGTACGT\n", stdout=target, check=True
        )
    subprocess.run(["samtools", "faidx", str(fasta)], check=True)
    bwa_mem2_index = Path(f"{fasta}.0123")
    bwa_mem2_index.write_bytes(b"index")
    manifest_path(fasta).write_text("{}", encoding="utf-8")
    (genomes / "hs37d5.fa.gz.partial").write_bytes(b"partial")
    (work / "clinvar_hg38.vcf.gz").write_bytes(b"not yet indexed")
    config = get_config_path()
    with config.open("a", encoding="utf-8") as file:
        file.write(f"\nreference_fasta = {json.dumps(str(fasta))}\n")
    reload_settings()

    params = {"ref": str(work), "network": "off"}
    with build_lock(f"{fasta}.bwa-index.lock"):
        status, job = client.request(
            "POST", "/ops/ref/status?wait=30", {**params, "inventory_only": True}
        )
    assert (status, job["status"]) == (200, "succeeded"), job
    details = job["result"]["details"]
    installed = next(row for row in details["genomes"] if row["name"] == fasta.name)
    assert installed["configured"] and installed["faiIndex"] and installed["gziIndex"]
    assert installed["indexing"] is True
    clinvar = details["annotations"]["clinvar"]["hg38"]
    assert clinvar["file"] and not clinvar["installed"]
    status, job = client.request("POST", "/ops/ref/library-list?wait=30", params)
    assert (status, job["status"]) == (200, "succeeded"), job
    rows = {row["code"]: row["status"] for row in job["result"]["details"]["genomes"]}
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

    with _serve(tmp_path, [work], allow_destructive=True) as server:
        params = {"ref": str(work), "genome": "hs38"}
        status, job = server.request("POST", "/ops/ref/library-delete?wait=30", params)
        assert (status, job["status"]) == (200, "failed"), job
        assert "reference_fasta" in job["error"]["message"]
        assert fasta.is_file() and index.is_file() and dictionary.is_file()
        config.write_text(original, encoding="utf-8")
        reload_settings()
        status, job = server.request("POST", "/ops/ref/library-delete?wait=30", params)
        assert (status, job["status"]) == (200, "succeeded"), job
        assert not fasta.exists() and not index.exists() and not dictionary.exists()
        assert configured.is_file()


def test_1999_reference_confirmation_cannot_follow_a_changed_genomes_folder(
    tmp_path: Path, work: Path
) -> None:
    config = get_config_path()
    original = config.read_text(encoding="utf-8")
    old, new = work / "old-genomes", work / "new-genomes"
    for folder in (old, new):
        folder.mkdir()
        (folder / "hs38.fa.gz").write_bytes(folder.name.encode())

    def select(folder: Path) -> None:
        config.write_text(
            original + f"\nreference_genome_library = {json.dumps(str(folder))}\n",
            encoding="utf-8",
        )
        reload_settings()

    select(old)
    with _serve(tmp_path, [work], allow_destructive=True) as server:
        status, listed = server.request(
            "POST", "/ops/ref/library-list?wait=30", {"ref": str(work)}
        )
        assert (status, listed["status"]) == (200, "succeeded"), listed
        token = next(
            row["removal_token"]
            for row in listed["result"]["details"]["genomes"]
            if row["code"] == "hs38"
        )
        assert token
        select(new)
        status, job = server.request(
            "POST",
            "/ops/ref/library-delete?wait=30",
            {"ref": str(work), "genome": "hs38", "expected": token},
        )
        assert (status, job["status"]) == (200, "failed"), job
        assert "has changed" in job["error"]["message"]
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


def test_1999_catalog_is_readable_without_an_allowed_local_library(
    client: Client, work: Path
) -> None:
    with get_config_path().open("a", encoding="utf-8") as file:
        file.write(
            f"\nreference_library = {json.dumps(str(work))}\n"
            f"reference_genome_library = {json.dumps(str(work.parent / 'offline-drive'))}\n"
        )
    reload_settings()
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
    assert all(g["status"] == "unknown" and g["removal_token"] is None for g in genomes)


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


def test_1999_offline_annotations_do_not_hide_the_local_genome_library(
    client: Client, work: Path
) -> None:
    fasta = work / "hs38.fa.gz"
    fasta.write_bytes(b"local genome")
    with get_config_path().open("a", encoding="utf-8") as file:
        file.write(
            f"\nreference_library = {json.dumps(str(work / 'offline-drive'))}\n"
            f"reference_genome_library = {json.dumps(str(work))}\n"
        )
    reload_settings()
    status, inventory = client.request(
        "POST", "/ops/ref/status?wait=30", {"inventory_only": True}
    )
    assert (status, inventory["status"]) == (200, "succeeded"), inventory
    details = inventory["result"]["details"]
    assert details["referenceLibrary"]["exists"] is False
    assert details["referenceGenomeLibrary"]["available"] is True
    assert details["annotations"] == {}
    assert [row["name"] for row in details["genomes"]] == [fasta.name]


def test_1999_running_removal_reserves_the_server_until_its_worker_exits(
    tmp_path: Path, work: Path
) -> None:
    folder = work / "genomes"
    folder.mkdir()
    fasta = folder / "hs38.fa.gz"
    fasta.write_bytes(b"catalog reference")
    params = {"ref": str(work), "genome": "hs38"}
    with _serve(tmp_path, [work], max_jobs=2, allow_destructive=True) as server:
        with shared_file_lock(genome_restart_dir(fasta), follow_symlinks=False):
            status, removal = server.request("POST", "/ops/ref/library-delete", params)
            assert (status, removal["status"]) == (202, "running"), removal
            status, refused = server.request(
                "POST", "/ops/ref/status", {"ref": str(work)}
            )
            assert (status, refused["error"]["code"]) == (409, "in_use")
            assert fasta.is_file()
        status, job = server.request("GET", f"/jobs/{removal['id']}?wait=30")
        assert (status, job["status"]) == (200, "succeeded"), job
        assert not fasta.exists()
        status, job = server.request(
            "POST", "/ops/ref/status?wait=30", {"ref": str(work)}
        )
        assert (status, job["status"]) == (200, "succeeded"), job


def test_ref_library_requests_must_name_a_genome():
    # PR #458 review: a request without `install` was accepted as a job.
    with pytest.raises(RequestError, match="ref library --list") as refused:
        params_from_json(find("ref/library"), {})
    assert refused.value.code == "usage"


def test_deps_check_answers_with_the_tool_path(tmp_path, work):
    with _serve(tmp_path, [work]) as client:
        status, body = client.request(
            "POST", "/ops/deps/check?wait=60", {"tool": "samtools"}
        )
    assert (status, body["status"]) == (200, "succeeded"), body
    assert body["kind"] == "query"
    assert Path(body["result"]["details"]["path"]).name.startswith("samtools")
