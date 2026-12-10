"""Checksum verification may read cloud files only with exact server approval."""

import gzip
import hashlib
import json
import struct
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.server_helpers import _serve
from tests.test_online_only_approvals import _offline
from tests.test_online_only_files import _forbid_reads
from tests.test_online_only_files_remaining import _write_download_manifest
from tests.test_pharmcat_resources import reference_archive
from wgsextract_cli.api import VepDownloadParams, VepVerifyParams
from wgsextract_cli.api._specs import _target_cnv_data as giab
from wgsextract_cli.commands import _vep_rs_cache as vep_rs
from wgsextract_cli.commands.health import target_cnv_data
from wgsextract_cli.commands.vcf import clair3_models
from wgsextract_cli.core import (
    acmg_regions,
    bigwig_resources,
    execution_context,
    gnomad_sv,
    methylation_annotations,
    native_deepvariant,
    pharmcat_resources,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.ref_library.download_manifest import verify_if_recorded
from wgsextract_cli.core.ref_library.download_resume import read_source, write_source
from wgsextract_cli.core.ref_library.segmented import Revision, saved_revision
from wgsextract_cli.core.resource_mirrors import download_mirror, mirror_for
from wgsextract_cli.server.job_record import Job, job_timestamp, save_record
from wgsextract_cli.server.job_rerun_plan import describe_rerun
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import PathGuard, RequestError, find
from wgsextract_cli.server.preflight import estimate


def _verify_with_consent(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    verify: Callable[[], object],
    expected: object,
) -> None:
    _offline(monkeypatch, path)
    with monkeypatch.context() as patch, execution_context.bound(server_job=True):
        attempts = _forbid_reads(patch, {path})
        with pytest.raises(OnlineOnlyError, match="Make .* available on this device"):
            verify()
        with (
            execution_context.bound(
                approved_online_only=frozenset(
                    {execution_context.online_only_key(path.parent)}
                )
            ),
            pytest.raises(OnlineOnlyError, match="Make .* available on this device"),
        ):
            verify()
        assert attempts == []
    assert verify() == expected  # The same bytes still verify at the CLI.
    with execution_context.bound(
        server_job=True,
        approved_online_only=frozenset({execution_context.online_only_key(path)}),
    ):
        assert verify() == expected


@pytest.mark.parametrize("track", ["phylop", "gerp"])
def test_verify_catalog_bigwig_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, track: str
) -> None:
    path = tmp_path / f"{track}_hg38.bw"
    data = b"synthetic pinned bigwig"
    path.write_bytes(data)
    url = (
        bigwig_resources.PHYLOP_URLS
        if track == "phylop"
        else bigwig_resources.GERP_URLS
    )["hg38"]
    pin = mirror_for(url)
    assert pin is not None
    monkeypatch.setitem(pin, "sha256", hashlib.sha256(data).hexdigest())
    _verify_with_consent(
        monkeypatch,
        path,
        lambda: bigwig_resources.verify_catalog_bigwig(path, url),
        True,
    )


def test_detailed_mask_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(settings, "reference_library", str(tmp_path))
    data = gzip.compress(b"chr1\t10\t30\n")
    digest = hashlib.sha256(data).hexdigest()
    monkeypatch.setitem(giab.DIGESTS, "hg38", (digest, digest))
    cache = giab.mask_cache()
    cache.mkdir(parents=True)
    paths = [cache / name for name, _, _ in giab.giab_tracks("hg38")]
    for path in paths:
        path.write_bytes(data)
    _verify_with_consent(
        monkeypatch,
        paths[0],
        lambda: target_cnv_data._detailed_mask("hg38").intervals,
        {"1": [(10, 30)]},
    )


def test_ensure_pharmcat_reference_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = pharmcat_resources.REFERENCE_FASTA
    data = reference_archive(
        {
            fasta: b"reference",
            fasta + ".fai": b"chr1\t1\t0\t1\t2\n",
            fasta + ".gzi": struct.pack("<Q", 0),
        }
    )
    monkeypatch.setattr(
        pharmcat_resources, "REFERENCE_SHA256", hashlib.sha256(data).hexdigest()
    )
    archive = tmp_path / pharmcat_resources.REFERENCE_ARCHIVE
    archive.write_bytes(data)

    def verify() -> bytes:
        # Offline at both entry points. Recreate the same archive path after
        # the CLI publishes it so the server exercises the archive too.
        with execution_context.bound(
            network_mode="off",
            allow_downloads=not execution_context.current().server_job,
        ):
            path = Path(pharmcat_resources.ensure_reference(str(tmp_path)))
        installed = path.read_bytes()
        for name in pharmcat_resources.REFERENCE_FILES:
            (tmp_path / name).unlink()
        archive.write_bytes(data)
        _offline(monkeypatch, archive)
        return installed

    _verify_with_consent(monkeypatch, archive, verify, b"reference")


@pytest.mark.parametrize("cloud_file", ["source", "marker"])
def test_reuse_staged_vep_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloud_file: str
) -> None:
    source, marker = tmp_path / "source.fa.gz", tmp_path / "source.fa.gz.ok"
    data = b"completed Ensembl download"
    source.write_bytes(data)
    marker.write_text(hashlib.sha256(data).hexdigest(), encoding="ascii")
    _verify_with_consent(
        monkeypatch,
        source if cloud_file == "source" else marker,
        lambda: vep_rs._reuse_staged(source),
        True,
    )


def test_verify_clair3_model_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = tmp_path / "r941_prom_sup_g5014"
    model.mkdir()
    data = b"synthetic Clair3 weights"
    for name in clair3_models.MODEL_FILES:
        (model / name).write_bytes(data)
    monkeypatch.setitem(
        clair3_models.pinned_models(),
        model.name,
        {
            "files": dict.fromkeys(
                clair3_models.MODEL_FILES, hashlib.sha256(data).hexdigest()
            ),
            "url": "https://example.invalid/clair3",
        },
    )
    _verify_with_consent(
        monkeypatch,
        model / clair3_models.MODEL_FILES[0],
        lambda: clair3_models.verify_model(model)["verified"],
        True,
    )


@pytest.mark.parametrize("cloud_file", ["asset", "receipt"])
def test_verify_if_recorded_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloud_file: str
) -> None:
    asset = tmp_path / "managed.vcf.gz"
    asset.write_bytes(b"managed public annotation")
    receipt = _write_download_manifest(asset)
    _verify_with_consent(
        monkeypatch,
        asset if cloud_file == "asset" else receipt,
        lambda: verify_if_recorded(asset),
        True,
    )


def test_verify_vep_rs_cache_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    params = VepVerifyParams(vep_cache=tmp_path, engine="vep-rs")
    version = params.version_dir()
    transcript = version / "transcripts" / "1"
    transcript.mkdir(parents=True)
    (version / "info.json").write_text(
        json.dumps({"assembly": params.assembly, "species": params.species}),
        encoding="utf-8",
    )
    path = transcript / "transcripts.json.gz"
    data = gzip.compress(b'{"transcripts": []}')
    path.write_bytes(data)
    (version / "CHECKSUMS.sha256").write_text(
        f"{hashlib.sha256(data).hexdigest()}  {path.relative_to(version).as_posix()}\n",
        encoding="utf-8",
    )
    _verify_with_consent(
        monkeypatch, path, lambda: vep_rs.verify_vep_rs_cache(params), None
    )


def test_installed_gnomad_sv_table_requires_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cat = gnomad_sv.CATALOGUES["sr", "hg38"]
    table = gnomad_sv.folder(str(tmp_path)) / cat.table
    table.parent.mkdir(parents=True)
    data = b"synthetic installed gnomAD table"
    table.write_bytes(data)
    Path(f"{table}.tbi").touch()
    gnomad_sv.receipt_path(table).write_text(
        json.dumps(
            {
                "sources": [source.sha256 for source in cat.files],
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    _verify_with_consent(
        monkeypatch, table, lambda: gnomad_sv.installed_table(str(tmp_path), cat), table
    )


def test_native_deepvariant_weights_require_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"synthetic DeepVariant weights"
    digests = native_deepvariant.WEIGHTS_SHA256["WGS"]
    for name in digests:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        monkeypatch.setitem(digests, name, hashlib.sha256(data).hexdigest())
    monkeypatch.setitem(settings, native_deepvariant.WEIGHTS_SETTING, str(tmp_path))
    _verify_with_consent(
        monkeypatch,
        tmp_path / next(iter(digests)),
        lambda: native_deepvariant.weights_evidence("WGS")["verified"],
        True,
    )


def test_pinned_hg38_cpg_islands_require_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(settings, "reference_library", str(tmp_path))
    path = methylation_annotations.hg38_island_path()
    path.parent.mkdir()
    data = gzip.compress(b"synthetic UCSC CpG island table")
    path.write_bytes(data)
    monkeypatch.setattr(
        methylation_annotations, "HG38_ISLAND_SHA256", hashlib.sha256(data).hexdigest()
    )
    _verify_with_consent(monkeypatch, path, methylation_annotations._hg38_islands, data)


def test_acmg_repair_checks_retained_bed_with_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag = "lcr"
    path = tmp_path / acmg_regions.region_name(flag)
    data = b"synthetic interval track"
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    manifest = {
        "databases": {flag: {"file": path.name, "bytes": len(data), "sha256": digest}}
    }
    _verify_with_consent(
        monkeypatch,
        path,
        lambda: acmg_regions.verified_region_bed(tmp_path, manifest, flag),
        digest,
    )


def test_single_download_resume_reads_source_with_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.invalid/reference"
    partial = tmp_path / "asset.partial"
    revision = Revision(size=10, etag='"v1"')
    write_source(url, partial, revision)
    _verify_with_consent(
        monkeypatch,
        Path(f"{partial}.source"),
        lambda: read_source(partial),
        (hashlib.sha256(url.encode()).hexdigest(), revision),
    )


def test_segmented_download_resume_reads_state_with_exact_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.invalid/reference"
    revision = Revision(size=10, etag='"v1"')
    state = tmp_path / "asset.partial.segments"
    state.write_text(
        json.dumps(
            {
                "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
                **revision.to_json(),
                "received": {"0": 10},
            }
        ),
        encoding="utf-8",
    )
    _verify_with_consent(
        monkeypatch,
        state,
        lambda: saved_revision(str(state), url),
        revision,
    )


def test_download_mirror_requires_approval_before_opening_assembled_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"synthetic completed mirror prefix"
    digest = hashlib.sha256(data).hexdigest()
    target = tmp_path / "asset"
    staged = tmp_path / "asset.mirror" / "assembled"
    staged.parent.mkdir()
    staged.write_bytes(data)
    entry = {
        "size": len(data),
        "sha256": digest,
        "parts": [
            {
                "size": len(data),
                "sha256": digest,
                "url": "https://example.invalid/asset",
            }
        ],
    }

    def verify() -> bytes:
        assert download_mirror(entry, str(target), None, None, digest)
        installed = target.read_bytes()
        staged.parent.mkdir()
        target.replace(staged)
        _offline(monkeypatch, staged)
        return installed

    _verify_with_consent(monkeypatch, staged, verify, data)


def _review_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> tuple[dict[str, Any], Path]:
    params: dict[str, Any] = {"outdir": str(tmp_path)}
    if op == "vep/download":
        request = VepDownloadParams(
            vep_cache=tmp_path, engine="vep-rs", variations=False
        )
        cloud = vep_rs.staging_dir(request) / "Homo_sapiens.GRCh38.116.gff3.gz"
        cloud.parent.mkdir(parents=True)
        cloud.with_name(f"{cloud.name}.ok").write_text("", encoding="ascii")
        params = request.to_dict()
    elif op == "vep/verify":
        request = VepVerifyParams(vep_cache=tmp_path, engine="vep-rs")
        version = request.version_dir()
        version.mkdir(parents=True)
        cloud = version / "protein.json.gz"
        (version / "CHECKSUMS.sha256").write_text(
            f"{'a' * 64}  {cloud.name}\n", encoding="utf-8"
        )
        params = request.to_dict()
    elif op == "vcf/clair3":
        for name in clair3_models.MODEL_FILES:
            (tmp_path / name).write_bytes(b"weight")
        cloud = tmp_path / clair3_models.MODEL_FILES[0]
        params.update(input=str(tmp_path / "sample.bam"), model=str(tmp_path))
    elif op == "methylation/regions":
        monkeypatch.setitem(settings, "reference_library", str(tmp_path))
        cloud = methylation_annotations.hg38_island_path()
        cloud.parent.mkdir()
        params.update(
            input=str(tmp_path / "sample.bed"),
            ref=str(tmp_path / "ref.fa"),
            preset="cpg-islands",
            build="hg38",
        )
    elif op == "health/target-cnv":
        monkeypatch.setitem(settings, "reference_library", str(tmp_path))
        name, _, _ = next(giab.giab_tracks("hg38"))
        cloud = giab.mask_cache() / name
        cloud.parent.mkdir(parents=True)
        params.update(
            input=str(tmp_path / "sample.bam"),
            bed=str(tmp_path / "targets.bed"),
            download=True,
        )
    else:
        sample = tmp_path / "sample.vcf"
        sample.write_text(
            "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
            encoding="utf-8",
        )
        params.update(input=str(sample), ref=str(tmp_path))
        if op == "health/pgx":
            params.pop("ref")
            monkeypatch.setitem(settings, "reference_library", str(tmp_path))
            cloud = tmp_path / "pharmcat" / pharmcat_resources.REFERENCE_ARCHIVE
        else:
            cloud = tmp_path / "downloads" / "phylop_hg38.bw"
        cloud.parent.mkdir()
    cloud.write_bytes(b"synthetic cloud asset")
    return json.loads(json.dumps(params, default=str)), cloud


@pytest.mark.parametrize(
    "op",
    [
        "vcf/phylop",
        "health/target-cnv",
        "health/pgx",
        "methylation/regions",
        "vcf/clair3",
        "vep/download",
        "vep/verify",
    ],
)
def test_checksum_estimate_discloses_but_never_opens_online_only_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    params, cloud = _review_case(tmp_path, monkeypatch, op)
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})
    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        report = estimate({"op": op, "params": params}, guard, manager)
        assert report["online_only_digest"]
        assert any(
            row["code"] == "input_online_only" and row["path"] == str(cloud)
            for row in report["diagnostics"]
        )
        submission = manager.prepare_submission(find(op), params, guard)
        with pytest.raises(RequestError) as error:
            submission.require_admissible()
        assert error.value.code == "file_online_only"
        assert submission.require_admissible(
            allow_online_only=True, online_only_digest=report["online_only_digest"]
        ) == frozenset({execution_context.online_only_key(cloud)})
    finally:
        manager.shutdown()
    assert attempts == []


@pytest.mark.parametrize(
    "op",
    ["vcf/phylop", "health/pgx", "methylation/regions", "vcf/clair3", "vep/verify"],
)
def test_offline_rerun_review_discloses_checksum_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    params, cloud = _review_case(tmp_path, monkeypatch, op)
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})
    job = Job(
        id="interrupted-checksum",
        op=op,
        kind="job",
        status="interrupted",
        params=params,
    )
    with pytest.raises(RequestError) as error:
        describe_rerun(job.snapshot(), PathGuard([tmp_path]))
    assert error.value.code == "file_online_only"
    assert cloud.name in str(error.value)
    assert attempts == []


def test_vep_rerun_review_keeps_cloud_and_public_download_approval_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    params, cloud = _review_case(tmp_path, monkeypatch, "vep/download")
    job = Job(
        id="interrupted-vep",
        op="vep/download",
        kind="job",
        status="interrupted",
        started=job_timestamp(),
        params={**params, "network": "full"},
    )
    records = tmp_path / "state" / "jobs"
    records.mkdir(parents=True)
    save_record(records, job.record())
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})
    with _serve(tmp_path, [tmp_path], network="full") as client:
        route = f"/jobs/{job.id}/rerun"
        status, refusal = client.request("GET", route)
        assert status == 409
        assert refusal["error"]["code"] == "file_online_only"
        assert refusal["online_only"]["files"] == [cloud.name]
        approve_file = (
            "allow_online_only=1&online_only_digest=" + refusal["online_only"]["digest"]
        )
        status, plan = client.request("GET", f"{route}?{approve_file}")
        assert status == 200 and plan["kind"] == "public-download"
        status, denied = client.request("POST", f"{route}?resume=1&{approve_file}")
        assert (status, denied["error"]["code"]) == (
            403,
            "download_confirmation_required",
        )
        assert client.request(
            "POST", f"{route}?resume=1&download=1&network=full&plan={plan['plan']}"
        ) == (409, refusal)
    assert attempts == []


def test_reviewed_bigwig_public_download_cannot_authorize_a_cloud_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = tmp_path / "downloads" / "phylop_hg38.bw"
    cloud.parent.mkdir()
    cloud.write_bytes(b"synthetic cached track")
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})
    with _serve(tmp_path, [tmp_path]) as client:
        status, result = client.request(
            "POST",
            "/downloads",
            {
                "kind": "resource",
                "id": "phylop",
                "options": {"ref": str(tmp_path)},
            },
        )
        assert status == 409
        assert result["error"]["code"] == "file_online_only"
        assert result["online_only"]["files"] == [cloud.name]
    assert attempts == []
