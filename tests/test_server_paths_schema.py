"""Focused server_paths schema regressions."""

import json
import typing
from pathlib import Path
from typing import Any

import pytest

from tests.server_path_cases import (
    _ALIGN_REQUESTS,
    _CALLER_OPS,
    _CALLER_PATHS,
    _COMPANIONS,
    _DATA,
    _EVERY_PATH,
    _EXAMPLE_PATHS,
    _METHYLATION_PATHS,
    _PET_ANALYZE_PATHS,
    _PET_ANALYZE_REQUESTS,
    _REF_PATHS,
    _REPAIR_PATHS,
    _SIGN_PATHS,
    _SIGN_REQUESTS,
    _TYPING_PATHS,
    _VCF_PATHS,
    _VEP_PATHS,
    _base_request,
    _path_value,
    _RecordingFlavour,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.server.operation_specs import (
    find_spec as find,
)
from wgsextract_cli.server.operation_specs import (
    find_tool_spec as find_tool,
)
from wgsextract_cli.server.path_guard import PathGuard, RequestError, params_from_json

_WINDOWS_GUARD = PathGuard([_DATA], pathmod=_RecordingFlavour())
_WINDOWS_DESTRUCTIVE_GUARD = PathGuard(
    [_DATA], allow_destructive=True, pathmod=_RecordingFlavour()
)
_VERIFIED_ALLOWED: set[tuple[str, bool, str]] = set()


def _check_allowed_once(
    guard: PathGuard, op: str, body: dict[str, Any], *, destructive: bool = False
) -> None:
    key = (op, destructive, json.dumps(body, sort_keys=True))
    if key not in _VERIFIED_ALLOWED:
        guard.check(params_from_json(find(op), body))
        _VERIFIED_ALLOWED.add(key)


def test_cohort_1288_manifest_children_are_not_http_or_mcp_inputs():
    with pytest.raises(RequestError) as refused:
        find("cohort/summarize")
    assert refused.value.code == "unknown_op"
    assert find_tool("cohort_summarize") is None


def test_1786_folder_policy_refuses_nul_in_run_and_request_paths(tmp_path):
    from wgsextract_cli.core import read_scope

    malformed = str(tmp_path / "input") + "\0.bam"
    with read_scope.limited_to_folders([tmp_path]):
        assert not read_scope.may_follow(malformed)
    with pytest.raises(RequestError) as refused:
        PathGuard([tmp_path]).check_path("input", malformed)
    assert (refused.value.status, refused.value.code) == (400, "usage")


@pytest.mark.parametrize(
    ("op", "field"),
    [
        *(("reads/align", f) for f in ("r1", "r2", "input", "ref", "outdir")),
        *(
            ("reads/realign", f)
            for f in ("input", "r1", "r2", "input_ref", "ref", "outdir")
        ),
    ],
)
@pytest.mark.parametrize(
    "value", ["D:evil.fq", r"D:\evil.fq", r"\\host\share\evil.fq", "evil.fq"]
)
def test_path_guard_covers_every_alignment_path(op, field, value):
    # PR #445: align and realign became server jobs; each file they read or
    # write must be inside an allowed folder, drive-relative names included.
    guard = _WINDOWS_GUARD
    allowed = {**_ALIGN_REQUESTS[op], "outdir": r"C:\data"}
    _check_allowed_once(guard, op, allowed)
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), {**allowed, field: value}))
    assert refused.value.code in ("usage", "path_not_allowed")


def test_1924_server_rejects_an_unsafe_alignment_sample(tmp_path):
    sample = "sample\tname"
    with pytest.raises(RequestError) as refused:
        params_from_json(
            find("reads/align"), {"r1": str(tmp_path / "reads.fq"), "sample": sample}
        )
    assert (refused.value.status, refused.value.code) == (400, "usage")
    assert repr(sample) in str(refused.value)


@pytest.mark.parametrize(
    ("op", "field"),
    [(op, item.name) for op, item in _VCF_PATHS],
    ids=[f"{op}-{item.name}" for op, item in _VCF_PATHS],
)
@pytest.mark.parametrize(
    "value", ["D:evil.vcf", r"D:\evil.vcf", r"\\host\share\evil.vcf", "evil.vcf"]
)
def test_path_guard_covers_every_vcf_path(op, field, value):
    # #346: the VCF-file commands became server operations; each file they
    # read or write must be inside an allowed folder, drive-relative included.
    guard = _WINDOWS_GUARD
    allowed = {
        **_base_request(op),
        "vcf_input": r"C:\data\in.vcf.gz",
        "outdir": r"C:\data",
    }
    _check_allowed_once(guard, op, allowed)
    item = next(f for f in find(op).fields() if f.name == field)
    bad = [value] if typing.get_origin(item.base_type) is tuple else value
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), {**allowed, field: bad}))
    assert refused.value.code in ("usage", "path_not_allowed")


@pytest.mark.parametrize("field", ["callset", "gvcf"])
@pytest.mark.parametrize(
    "path", [r"D:\other\unsafe.vcf", r"D:unsafe.vcf", "unsafe.vcf"]
)
def test_compare_1295_path_guard_checks_paths_inside_labelled_values(field, path):
    guard = PathGuard([r"C:\data"], pathmod=_RecordingFlavour())
    op = find("vcf/compare")
    allowed = {
        "callset": [r"a=C:\data\a.vcf", r"b=C:\data\b.vcf"],
        "gvcf": [r"b=C:\data\b.g.vcf"],
        "reference_evidence": "gvcf",
        "outdir": r"C:\data",
    }
    guard.check(params_from_json(op, allowed))
    bad = [rf"b={path}"]
    if field == "callset":
        bad.insert(0, r"a=C:\data\a.vcf")
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(op, {**allowed, field: bad}))
    assert refused.value.code in ("usage", "path_not_allowed")


@pytest.mark.parametrize(
    ("op", "field"),
    [(op, item.name) for op, item in _REF_PATHS],
    ids=[f"{op}-{item.name}" for op, item in _REF_PATHS],
)
@pytest.mark.parametrize(
    "value", ["D:evil.fa", r"D:\evil.fa", r"\\host\share\evil.fa", "evil.fa"]
)
def test_path_guard_covers_every_ref_path(op, field, value):
    # #346: the ref commands became server operations; each file or library
    # they read or write must be inside an allowed folder.
    guard = _WINDOWS_DESTRUCTIVE_GUARD
    item = next(f for f in find(op).fields() if f.name == field)
    allowed = {
        **_base_request(op),
        **_COMPANIONS.get((op, field), {}),
        field: _path_value(item, rf"{_DATA}\{field}"),
    }
    _check_allowed_once(guard, op, allowed, destructive=True)
    bad = {**allowed, field: _path_value(item, value)}
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), bad))
    assert refused.value.code in ("usage", "path_not_allowed")


@pytest.mark.parametrize("dataset", ["regulatory", "gtex"])
def test_fixed_track_checks_configured_unc_ref_before_library_lookup(
    monkeypatch, dataset
):
    unc = r"\\host\share\evil.fa"
    monkeypatch.setitem(settings, "reference_fasta", unc)
    filesystem = _RecordingFlavour()
    guard = PathGuard([_DATA], pathmod=filesystem)
    filesystem.opened.clear()
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find("data/get"), {"dataset": dataset}))
    assert refused.value.code == "path_not_allowed"
    assert not filesystem.opened


@pytest.mark.parametrize(
    ("op", "field"),
    [(op, item.name) for op, item in _PET_ANALYZE_PATHS],
    ids=[f"{op}-{item.name}" for op, item in _PET_ANALYZE_PATHS],
)
@pytest.mark.parametrize(
    "value", ["D:evil.fq", r"D:\evil.fq", r"\\host\share\evil.fq", "evil.fq"]
)
def test_path_guard_covers_every_pet_and_analyze_path(op, field, value):
    # #346: analyze became server operations; each file they
    # read or write must be inside an allowed folder, drive-relative included.
    guard = _WINDOWS_GUARD
    allowed = {**_PET_ANALYZE_REQUESTS[op], "outdir": r"C:\data"}
    if "outdir" not in {f.name for f in find(op).fields()}:
        del allowed["outdir"]
    _check_allowed_once(guard, op, allowed)
    item = next(f for f in find(op).fields() if f.name == field)
    bad = [value] if typing.get_origin(item.base_type) is tuple else value
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), {**allowed, field: bad}))
    assert refused.value.code in ("usage", "path_not_allowed")


def test_pet_and_analyze_paths_cover_every_file():
    assert {(op, item.name) for op, item in _PET_ANALYZE_PATHS} == {
        ("workflow/run", "vcf_inputs"),
        ("workflow/run", "input"), ("workflow/run", "ref"),
        ("workflow/run", "outdir"), ("workflow/batch", "directory"),
        ("workflow/batch", "output"),
    }  # fmt: skip


def test_vcf_paths_cover_every_resource():
    # Every annotation data file, the trio's members and outside calls are
    # guarded; PharmCAT's pipeline folder runs code, so requests can't set it.
    guarded = {item.name for _, item in _VCF_PATHS}
    assert {"clinvar_file", "cadd_indel_file", "am_file", "mother", "father",
            "proband", "mask", "pharmcat_json", "outside_call",
            "ann_vcf"} <= guarded  # fmt: skip
    assert {
        (op, field)
        for op in ("vcf/filter", "vcf/export")
        for field in ("bed", "gene_file")
    } <= {(op, item.name) for op, item in _VCF_PATHS}
    # PR #452 review: <ref>/pharmcat is the pipeline's default folder.
    for field in ("pharmcat_dir", "ref"):
        with pytest.raises(RequestError, match="can't be set by a server request"):
            params_from_json(find("health/pgx"), {field: r"C:\data\pc"})


def test_1290_gene_panel_checks_reference_index_path(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    ref = allowed / "ref.fa"
    ref.touch()
    outside = tmp_path / "outside.fai"
    outside.touch()
    try:
        (allowed / "ref.fa.fai").symlink_to(outside)
    except OSError:
        pytest.skip("can't create symlinks here")
    params = params_from_json(
        find("vcf/export"),
        {"vcf_input": str(allowed / "sample.vcf"), "ref": str(ref), "genes": ["BRCA1"]},
    )
    with pytest.raises(RequestError, match="ref_index") as refused:
        PathGuard([str(allowed)]).check(params)
    assert refused.value.code == "path_not_allowed"


@pytest.mark.parametrize(
    ("op", "field"),
    [(op, item.name) for op, item in _CALLER_PATHS],
    ids=[f"{op}-{item.name}" for op, item in _CALLER_PATHS],
)
@pytest.mark.parametrize(
    "value", ["D:evil.bed", r"D:\evil.bed", r"\\host\share\evil.bed", r"sub\evil.bed"]
)
def test_path_guard_covers_every_caller_path(op, field, value):
    # #346: the BAM/CRAM variant callers became server operations; each file
    # they read or write (a DeepVariant region BED, a Clair3 model folder
    # included) must be inside an allowed folder, drive-relative included.
    guard = _WINDOWS_GUARD
    allowed = {"input": r"C:\data\a.bam", "outdir": r"C:\data"}
    _check_allowed_once(guard, op, allowed)
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), {**allowed, field: value}))
    assert refused.value.code in ("usage", "path_not_allowed")


@pytest.mark.parametrize(
    ("op", "field"),
    [(op, item.name) for op, item in _REPAIR_PATHS],
    ids=[f"{op}-{item.name}" for op, item in _REPAIR_PATHS],
)
@pytest.mark.parametrize(
    "value", ["D:evil.bam", r"D:\evil.bam", r"\\host\share\evil.bam", r"sub\evil.bam"]
)
def test_path_guard_covers_every_repair_path(op, field, value):
    # #478: the FTDNA repairs became server operations; the file each reads
    # or writes (an --output path included) must be inside an allowed folder.
    guard = _WINDOWS_GUARD
    allowed = {"input": r"C:\data\a.bam", "outdir": r"C:\data"}
    _check_allowed_once(guard, op, allowed)
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), {**allowed, field: value}))
    assert refused.value.code in ("usage", "path_not_allowed")


def test_repair_paths_cover_every_file():
    assert {(op, item.name) for op, item in _REPAIR_PATHS} == {
        ("reads/repair", "input"), ("reads/repair", "output"),
        ("reads/repair", "ref"), ("reads/repair", "outdir"),
        ("vcf/repair", "input"), ("vcf/repair", "output"),
        ("vcf/repair", "outdir"), ("vcf/repair", "vcf_input"), ("vcf/repair", "ref"),
    }  # fmt: skip


@pytest.mark.parametrize(
    ("op", "field"),
    [(op, item.name) for op, item in _SIGN_PATHS],
    ids=[f"{op}-{item.name}" for op, item in _SIGN_PATHS],
)
@pytest.mark.parametrize(
    "value",
    [
        "D:evil.pub",
        r"D:\evil.pub",
        r"\\host\share\evil.pub",
        r"sub\evil.pub",
        "~/evil.pub",
    ],
)
def test_path_guard_covers_every_sign_path(op, field, value):
    # #478: sign create/verify became server operations; every file they hash,
    # read a key or signature from, or write a manifest to must be inside an
    # allowed folder, and the signing key is never taken from a request.
    guard = _WINDOWS_GUARD
    allowed = _SIGN_REQUESTS[op]
    if field == "paths":
        value = [r"C:\data\a.bam", value]
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), {**allowed, field: value}))
    assert refused.value.code in ("usage", "path_not_allowed")
    assert repr(field) in str(refused.value)


def test_sign_paths_cover_every_file():
    assert {(op, item.name) for op, item in _SIGN_PATHS} == {
        ("sign/create", "paths"), ("sign/create", "output"),
        ("sign/create", "outdir"),
        ("sign/verify", "manifest"), ("sign/verify", "signature"),
        ("sign/verify", "public_key"), ("sign/verify", "allowed_signers"),
    }  # fmt: skip
    # The server never signs with a key a request names.
    with pytest.raises(RequestError) as refused:
        params_from_json(
            find("sign/create"), {**_SIGN_REQUESTS["sign/create"], "key": r"C:\data\id"}
        )
    assert refused.value.code == "usage"


def test_sign_requests_are_checked_before_a_job_is_queued():
    # PR #495 review: threads is an integer as elsewhere; conflicting trust
    # options and an empty path list are usage errors, not a dropped option
    # or a server error from a queued job.
    request = {"manifest": r"C:\data\SHA256SUMS", "threads": 4}
    assert params_from_json(find("sign/verify"), request).threads == 4
    for op, bad in (
        ("sign/verify", {**request, "public_key": "/k.pub", "allowed_signers": "/a"}),
        ("sign/create", {"paths": [], "outdir": r"C:\data"}),
    ):
        with pytest.raises(RequestError) as refused:
            params_from_json(find(op), bad)
        assert refused.value.code == "usage"


@pytest.mark.parametrize(
    "tool", ["D:evil", r"D:\evil", r"\\host\share\evil", r"sub\evil", "~/evil"]
)
def test_path_guard_covers_the_deps_check_tool(tool):
    # PR #495 review: shutil.which() probes a path-shaped tool name, which
    # could reach outside the allowed folders or a network share.
    guard = PathGuard([r"C:\data"], pathmod=_RecordingFlavour())
    guard.check(params_from_json(find("tools/check"), {"tool": "samtools"}))
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find("tools/check"), {"tool": tool}))
    assert refused.value.code in ("usage", "path_not_allowed")


@pytest.mark.parametrize(
    ("op", "field"),
    [(op, item.name) for op, item in _EXAMPLE_PATHS],
    ids=[f"{op}-{item.name}" for op, item in _EXAMPLE_PATHS],
)
@pytest.mark.parametrize(
    "value", ["D:evil", r"D:\evil", r"\\host\share\evil", r"sub\evil", "~/evil"]
)
def test_path_guard_covers_every_example_genome_path(op, field, value):
    # #478: library examples are server operations; the library a download
    # writes into, the Aspera key it reads and --ref must be inside an allowed folder.
    guard = (
        _WINDOWS_DESTRUCTIVE_GUARD
        if op == "library/examples/remove"
        else _WINDOWS_GUARD
    )
    allowed: dict[str, object] = {"mygenomes_library": r"C:\data"}
    if op == "library/examples/get":
        allowed["starter"] = True
    elif op == "library/examples/remove":
        allowed["test_genome"] = True
    _check_allowed_once(guard, op, allowed)
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), {**allowed, field: value}))
    assert refused.value.code in ("usage", "path_not_allowed")


def test_example_genome_paths_cover_every_file():
    assert {(op, item.name) for op, item in _EXAMPLE_PATHS} == {
        *(
            (f"library/examples/{verb}", field)
            for verb in ("list", "get", "remove")
            for field in ("mygenomes_library", "ref")
        ),
        ("library/examples/get", "aspera_key"),
    }
    assert find("library/examples/list").kind == "query"
    assert find("library/examples/get").kind == "job"
    assert find("library/examples/remove").deletes


def test_library_examples_aspera_key_allowed_as_read_only_input_outside_destination(
    tmp_path: Path,
):
    """#2181: aspera_key is a read-only input file, not a write destination."""
    from wgsextract_cli.server import job_paths

    dest = tmp_path / "library"
    dest.mkdir()
    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    key_file = key_dir / "aspera.openssh"
    key_file.write_text("PRIVATE KEY", encoding="utf-8")

    # Allow destination folder and only the exact key file as a read-only file grant outside dest.
    guard = PathGuard([dest], files=[key_file])
    op = find("library/examples/get")
    # aspera_key must NOT be marked writes=True.
    aspera_field = next(f for f in op.fields() if f.name == "aspera_key")
    assert aspera_field.spec.writes is False

    sub = job_paths.prepare_submission(
        op,
        {
            "example_ids": ["phase3-chrmt-vcf"],
            "method": "aspera",
            "aspera_key": str(key_file),
            "mygenomes_library": str(dest),
        },
        guard,
        allowed=[str(dest)],
        allowed_files=[str(key_file)],
        network="full",
        allow_large_download=True,
        rerun=False,
        default_outdir=None,
    )
    assert sub.values["aspera_key"] == str(key_file)
    assert sub.values["mygenomes_library"] == str(dest)


@pytest.mark.parametrize(
    ("op", "field"),
    [(op, item.name) for op, item in _TYPING_PATHS],
    ids=[f"{op}-{item.name}" for op, item in _TYPING_PATHS],
)
@pytest.mark.parametrize(
    "value",
    ["D:evil.fa", r"D:\evil.fa", r"\\host\share\evil.fa", r"sub\evil.fa", "~/evil.fa"],
)
def test_path_guard_covers_every_typing_path(op, field, value):
    # #478: the typing commands became server operations; each file they read
    # (an HLA index or STR catalog included) must be inside an allowed folder.
    guard = _WINDOWS_GUARD
    allowed = {"input": r"C:\data\a.bam", "outdir": r"C:\data"}
    if op == "health/target-cnv":
        allowed["bed"] = r"C:\data\targets.bed"
    _check_allowed_once(guard, op, allowed)
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), {**allowed, field: value}))
    assert refused.value.code in ("usage", "path_not_allowed")


def test_typing_paths_cover_every_file():
    assert {(op, item.name) for op, item in _TYPING_PATHS} == {
        *((f"health/{name}", f) for name in ("cyp2d6", "hla", "smn", "repeats", "target-cnv")
          for f in ("input", "ref", "outdir")),
        ("health/hla", "hla_index"), ("health/repeats", "catalog"),
        ("health/target-cnv", "bed"),
    }  # fmt: skip


@pytest.mark.parametrize("field", [item.name for item in _VEP_PATHS])
@pytest.mark.parametrize(
    "value", ["D:evil.vcf", r"D:\evil.vcf", r"\\host\share\evil.vcf", r"sub\evil.vcf"]
)
def test_path_guard_covers_every_vep_path(field, value):
    # #478: `annotate vep` became a server operation; every file or folder it
    # reads or writes must be inside an allowed folder.
    guard = _WINDOWS_GUARD
    allowed = {"input": r"C:\data\a.vcf.gz", "outdir": r"C:\data"}
    _check_allowed_once(guard, "annotate/vep", allowed)
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find("annotate/vep"), {**allowed, field: value}))
    assert refused.value.code in ("usage", "path_not_allowed")


def test_vep_paths_cover_every_file():
    assert {item.name for item in _VEP_PATHS} == {
        "input", "ref", "outdir", "vep_cache", "ploidy_file"
    }  # fmt: skip


def test_caller_paths_cover_every_file():
    guarded = {(op, item.name) for op, item in _CALLER_PATHS}
    assert {("call/small", "checkpoint"), ("call/small", "region"),
            ("call/small", "model"), ("call/sv", "tandem_repeats"),
            *((op, f) for op in _CALLER_OPS
              for f in ("input", "ref", "outdir"))} <= guarded  # fmt: skip
    # Region text and a bundled model's name aren't files, so they pass.
    guard = PathGuard([r"C:\data"], pathmod=_RecordingFlavour())
    allowed = {"input": r"C:\data\a.bam", "outdir": r"C:\data"}
    guard.check(
        params_from_json(find("call/small"), {**allowed, "region": "chr20:1-9"})
    )
    guard.check(
        params_from_json(
            find("call/small"), {**allowed, "model": "r1041_e82_400bps_sup_v500"}
        )
    )


@pytest.mark.parametrize("op", ["data/get", "data/check"])
@pytest.mark.parametrize("field", ["vep_cache", "ref"])
@pytest.mark.parametrize(
    "value", ["D:evil", r"D:\evil", r"\\host\share\evil", r"sub\evil"]
)
def test_path_guard_covers_every_vep_cache_path(op, field, value):
    # #478/#2181: `data get vep` and `data check vep` are server operations; the
    # cache folder and the library naming it must be inside an allowed folder.
    guard = _WINDOWS_GUARD
    allowed = {"dataset": "vep", "vep_cache": r"C:\data\vep", "ref": r"C:\data\lib"}
    _check_allowed_once(guard, op, allowed)
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), {**allowed, field: value}))
    assert refused.value.code in ("usage", "path_not_allowed")


@pytest.mark.parametrize("op", ["data/get", "data/check"])
def test_vep_cache_paths_cover_every_file(op):
    guarded = {f.name for f in find(op).fields() if f.spec.path or f.spec.may_name_file}
    assert {"vep_cache", "ref"} <= guarded


@pytest.mark.parametrize("field", [item.name for item in _METHYLATION_PATHS])
@pytest.mark.parametrize(
    "value", ["D:evil.bam", r"D:\evil.bam", r"\\host\share\evil.bam", r"sub\evil.bam"]
)
def test_path_guard_covers_every_methylation_path(field, value):
    # #478: `methylation pileup` became a server operation; every file or
    # folder it reads or writes must be inside an allowed folder.
    guard = _WINDOWS_GUARD
    allowed = {"input": r"C:\data\a.bam", "outdir": r"C:\data"}
    op = find("methylation/pileup")
    _check_allowed_once(
        guard, "methylation/pileup", {**allowed, "region": "chr20:1-9,chr21"}
    )
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(op, {**allowed, field: value}))
    assert refused.value.code in ("usage", "path_not_allowed")


def test_methylation_paths_cover_every_file():
    assert {item.name for item in _METHYLATION_PATHS} == {"input", "ref", "outdir"}


def test_1293_methylation_regions_server_cannot_download_or_follow_an_external_index(
    tmp_path,
):
    data = tmp_path / "data"
    data.mkdir()
    ref = data / "reference.fa"
    op = find("methylation/regions")
    body = {
        "input": str(data / "sample.bedmethyl"),
        "ref": str(ref),
        "build": "t2t",
        "preset": "promoters",
    }
    with pytest.raises(RequestError) as refused:
        params_from_json(op, {**body, "download": True})
    assert refused.value.code == "usage"
    try:
        (data / "reference.fa.fai").symlink_to(tmp_path / "outside.fai")
    except OSError:
        pytest.skip("creating symlinks is not permitted")
    with pytest.raises(RequestError) as refused:
        PathGuard([str(data)]).check(params_from_json(op, body))
    assert refused.value.code == "path_not_allowed"


@pytest.mark.parametrize(
    ("name", "role"),
    [
        ("reads.bam.bai", "alignment_index"),
        ("reads.csi", "alignment_index"),
        ("ref.fa.gz.fai", "alignment_reference_index"),
        ("ref.fa.gz.gzi", "alignment_reference_index"),
        ("ref.dict", "alignment_reference_dictionary"),
    ],
)
@pytest.mark.parametrize(
    "operation", ["health/pgx", "vcf/site-evidence", "health/panel/audit"]
)
def test_1477_server_rejects_external_pharmcat_alignment_sidecars(
    tmp_path: Path, name: str, role: str, operation: str
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.touch()
    try:
        (allowed / name).symlink_to(outside)
    except OSError:
        pytest.skip("can't create symlinks here")
    op = find(operation)
    params = params_from_json(
        op,
        {
            **(
                {"sites": str(allowed / "sites.tsv")}
                if operation == "vcf/site-evidence"
                else {"vcf_input": str(allowed / "sample.vcf")}
            ),
            **(
                {"panel": str(allowed / "panel.toml"), "research_panel": True}
                if operation == "health/panel/audit"
                else {}
            ),
            "alignment": str(allowed / "reads.bam"),
            "alignment_reference": str(allowed / "ref.fa.gz"),
        },
    )
    with pytest.raises(RequestError, match=role) as refused:
        PathGuard([str(allowed)]).check(params)
    assert refused.value.code == "path_not_allowed"


@pytest.mark.parametrize(("op", "field"), _EVERY_PATH, ids=map("-".join, _EVERY_PATH))
def test_every_path_of_every_operation_must_be_inside_an_allowed_folder(
    op: str, field: str, tmp_path: Path
) -> None:
    # #351 phase 2: the typed API brought 88 operations to the server with no
    # server code each. Whatever an operation is, a file it names outside the
    # allowed folders is refused before it runs.
    if op == "sign/create":
        # Signing computes the manifest location with the native filesystem.
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        guard = PathGuard([allowed], allow_destructive=True)
        body = {"paths": [str(allowed / "sample.bam")], "outdir": str(allowed)}
        outside_path = str(tmp_path / "outside.vcf.gz")
        guard.check(params_from_json(find(op), body))
    elif (op, field) == ("data/get", "chain"):
        # ybrowse --grch37 inspects the library's genomes folder natively.
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        guard = PathGuard([allowed], allow_destructive=True)
        body = {
            "dataset": "ybrowse",
            "grch37": True,
            "ref": str(allowed),
            "chain": str(allowed / "chain.gz"),
        }
        outside_path = str(tmp_path / "outside.chain.gz")
        guard.check(params_from_json(find(op), body))
    else:
        guard = _WINDOWS_DESTRUCTIVE_GUARD
        body = {**_base_request(op), **_COMPANIONS.get((op, field), {})}
        if op == "qc/vcf" and field in {
            "extra_vcf",
            "pedigree",
            "discvrseq_jar",
            "granite_path",
        }:
            body["engine"] = "granite" if field == "granite_path" else "variantqc"
        if (op, field) == ("health/pgx", "alignment_reference"):
            body["alignment"] = _DATA + r"\sample.bam"
        outside_path = (
            "E:/elsewhere/x.vcf.gz"
            if op in _ALIGN_REQUESTS
            else r"E:\elsewhere\x.vcf.gz"
        )
        _check_allowed_once(guard, op, body, destructive=True)
    item = next(f for f in find(op).fields() if f.name == field)
    base_val = body.get(field)
    outside_val = (
        [outside_path, *base_val[1:]]
        if isinstance(base_val, list) and len(base_val) > 1
        else _path_value(item, outside_path)
    )
    outside = {**body, field: outside_val}
    with pytest.raises(RequestError) as refused:
        guard.check(params_from_json(find(op), outside))
    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")
