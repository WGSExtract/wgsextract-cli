"""Focused server_paths resources regressions."""

import contextlib
import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import client as client
from tests.server_helpers import work as work
from wgsextract_cli.api._params import with_config_defaults
from wgsextract_cli.core import config
from wgsextract_cli.core.config import settings
from wgsextract_cli.server.operation_specs import find_spec as find
from wgsextract_cli.server.path_guard import PathGuard, RequestError, params_from_json


@pytest.fixture(scope="module")
def _home_relative_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Client, Path, Path]]:
    """Module-scoped native daemon with HOME/USERPROFILE pointed at a private root."""
    home_root = tmp_path_factory.mktemp("server_paths_resources_home")
    genomes = home_root / "lib" / "genomes"
    genomes.mkdir(parents=True)
    (genomes / "x.fa").write_bytes(b">chr1\nA\n")
    shared_config = home_root / "config.toml"
    shared_config.write_text("", encoding="utf-8")
    with contextlib.ExitStack() as stack:
        prev_env = {name: os.environ.get(name) for name in ("HOME", "USERPROFILE")}
        try:
            for name in ("HOME", "USERPROFILE"):
                os.environ[name] = str(home_root)
            with config.scoped_config(shared_config):
                shared_client = stack.enter_context(_serve(home_root, [genomes]))
        finally:
            for name, old in prev_env.items():
                if old is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old
        yield shared_client, home_root, genomes


def _remove_path_if_present(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except FileNotFoundError:
        pass


@pytest.fixture(scope="module")
def _resources_allowed_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Client, Path, Path, Path]]:
    """Module-scoped native daemon allowing only ``shared_allowed`` under ``shared_root``."""
    shared_root = tmp_path_factory.mktemp("server_paths_resources_allowed")
    shared_allowed = shared_root / "allowed"
    shared_allowed.mkdir()
    shared_config = shared_root / "config.toml"
    shared_config.write_text("", encoding="utf-8")
    with contextlib.ExitStack() as stack:
        with config.scoped_config(shared_config):
            shared_client = stack.enter_context(_serve(shared_root, [shared_allowed]))
        yield shared_client, shared_root, shared_allowed, shared_config


def test_1087_inferred_output_symlink_cannot_escape_allowed_input_folder(tmp_path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    try:
        (allowed / "WGSEv6").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")
    params = params_from_json(
        find("vcf/export"), {"vcf_input": str(allowed / "sample.vcf")}
    )
    with pytest.raises(RequestError) as error:
        PathGuard([allowed]).check(params)
    assert error.value.code == "path_not_allowed"


def test_1087_zip_request_is_refused_before_any_file_open(tmp_path, monkeypatch):
    guard = PathGuard([tmp_path])
    params = params_from_json(
        find("microarray/identify"), {"input": "//host/share/sample.zip"}
    )

    def forbidden_open(*args, **kwargs):
        raise AssertionError("an unvalidated request path was opened")

    monkeypatch.setattr("io.open", forbidden_open)
    with pytest.raises(RequestError) as error:
        guard.check(params)
    assert error.value.code == "path_not_allowed"


def test_1087_host_only_defaults_are_not_subject_to_request_path_restrictions(
    tmp_path, monkeypatch
):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    host_tool = tmp_path / "host-tools" / "pharmcat"
    monkeypatch.setitem(settings, "pharmcat_directory", str(host_tool))
    monkeypatch.delitem(settings, "output_directory", raising=False)
    op = find("health/pgx")

    checked = PathGuard([allowed]).check(
        params_from_json(op, {"vcf_input": str(allowed / "sample.vcf")})
    )

    assert checked.outdir == allowed / "WGSEv6"
    assert with_config_defaults(checked).pharmcat_dir == host_tool
    assert "pharmcat_dir" not in op.request_values(checked)


def test_1087_server_output_follows_the_vcf_override(tmp_path, monkeypatch):
    monkeypatch.delitem(settings, "output_directory", raising=False)
    checked = PathGuard([tmp_path]).check(
        params_from_json(
            find("vcf/export"),
            {
                "input": str(tmp_path / "old" / "sample.vcf"),
                "vcf_input": str(tmp_path / "current" / "sample.vcf"),
            },
        )
    )
    assert checked.outdir == tmp_path / "current" / "WGSEv6"


def test_1087_trio_proband_overrides_unused_inputs_for_output_inference(
    tmp_path, monkeypatch
):
    monkeypatch.delitem(settings, "output_directory", raising=False)
    checked = PathGuard([tmp_path]).check(
        params_from_json(
            find("vcf/trio"),
            {
                "input": str(tmp_path / "old" / "unused.bam"),
                "vcf_input": str(tmp_path / "old-vcf" / "unused.vcf"),
                "proband": str(tmp_path / "current" / "child.vcf"),
            },
        )
    )
    assert checked.outdir == tmp_path / "current" / "WGSEv6"


@pytest.mark.parametrize(
    ("op", "extra"),
    [
        ("data/get", {"dataset": "gene-map"}),
        ("data/get", {"dataset": "clinvar"}),
        ("ref/status", {}),
        ("ref/list", {}),
    ],
)
def test_path_guard_checks_the_library_above_a_genomes_fasta(tmp_path, op, extra):
    # PR #458 review: a FASTA in <library>/genomes names that library, which
    # these commands write into or read, so the library must be allowed too.
    genomes = tmp_path / "library" / "genomes"
    genomes.mkdir(parents=True)
    fasta = genomes / "hg38.fa"
    fasta.write_bytes(b">chr1\nA\n")
    params = params_from_json(find(op), {**extra, "ref": str(fasta)})
    with pytest.raises(RequestError) as refused:
        PathGuard([genomes]).check(params)
    assert refused.value.code == "path_not_allowed"
    PathGuard([tmp_path / "library", tmp_path / "datasets"]).check(params)


@pytest.mark.xdist_group("server_paths_resources_home_daemon")
@pytest.mark.parametrize(
    ("op", "extra"),
    [
        ("data/get", {"dataset": "clinvar"}),
        ("ref/status", {}),
        ("ref/list", {}),
    ],
)
def test_path_guard_checks_the_library_of_a_home_relative_fasta(
    _home_relative_daemon, monkeypatch, op, extra
):
    # PR #458 review: ~/lib/genomes/x.fa wasn't expanded before the library
    # check, so a server allowing only ~/lib/genomes wrote into ~/lib.
    shared_client, home_root, genomes = _home_relative_daemon
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home_root))
    status, body = shared_client.request(
        "POST", f"/ops/{op}", {**extra, "ref": "~/lib/genomes/x.fa"}
    )
    assert (status, body["error"]["code"]) == (403, "path_not_allowed")
    # A Python caller's Params are checked the same way.
    with pytest.raises(RequestError, match="outside the folders"):
        PathGuard([genomes]).check(find(op).params(**extra, ref="~/lib/genomes/x.fa"))


@pytest.mark.parametrize("op", ["call/impute", "data/get"])
def test_732_imputation_checks_the_library_above_an_allowed_fasta(tmp_path, op):
    genomes = tmp_path / "library" / "genomes"
    genomes.mkdir(parents=True)
    fasta = genomes / "hg38.fa"
    fasta.write_bytes(b">chr20\nA\n")
    request = {"ref": str(fasta), "chromosomes": "chr20"}
    if op == "call/impute":
        request["vcf_input"] = str(genomes / "chip.vcf.gz")
    else:
        request["dataset"] = "imputation"
    params = params_from_json(find(op), request)
    with pytest.raises(RequestError) as error:
        PathGuard([genomes]).check(params)
    assert error.value.code == "path_not_allowed"
    PathGuard([tmp_path / "library"]).check(params)


@pytest.mark.parametrize("op", ["call/impute", "data/get", "data/remove"])
@pytest.mark.parametrize("configured", ["reference_library", "reference_fasta"])
def test_732_omitted_imputation_ref_cannot_escape_allowed_roots(
    tmp_path, monkeypatch, op, configured
):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    genomes = outside / "genomes"
    genomes.mkdir(parents=True)
    fasta = genomes / "hg38.fa"
    fasta.write_bytes(b">chr20\nA\n")
    monkeypatch.delitem(settings, "reference_fasta", raising=False)
    monkeypatch.setitem(settings, "reference_library", str(outside))
    if configured == "reference_fasta":
        monkeypatch.setitem(settings, "reference_library", str(allowed))
        monkeypatch.setitem(settings, "reference_fasta", str(fasta))
    request = {"chromosomes": "chr20"}
    if op == "call/impute":
        request["vcf_input"] = str(allowed / "chip.vcf.gz")
    else:
        request["dataset"] = "imputation"
    with pytest.raises(RequestError) as error:
        PathGuard([allowed], allow_destructive=True).check(
            params_from_json(find(op), request)
        )
    assert error.value.code == "path_not_allowed"


@pytest.mark.parametrize(
    "activation", ["panel", "home_relative_panel", "null_sets", "download"]
)
def test_1287_audit_guards_the_implicit_calibration_model(
    tmp_path, monkeypatch, activation
):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    panel = allowed / "research.toml"
    panel.write_text(
        "[calibration]\n" if activation in {"panel", "home_relative_panel"} else "",
        encoding="utf-8",
    )
    reference = tmp_path / "outside"
    monkeypatch.setitem(settings, "reference_library", str(reference))
    request: dict[str, str | int | bool] = {
        "panel": str(panel),
        "vcf_input": str(allowed / "sample.vcf"),
        "research_panel": True,
    }
    if activation == "null_sets":
        request["null_sets"] = 100
    if activation == "download":
        request["download"] = True
    if activation == "home_relative_panel":
        monkeypatch.setenv("HOME", str(allowed))
        monkeypatch.setenv("USERPROFILE", str(allowed))
        request["panel"] = "~/research.toml"

    op = find("health/panel/audit")
    with pytest.raises(RequestError) as error:
        PathGuard([allowed]).check(params_from_json(op, request))
    assert error.value.code == "path_not_allowed"
    assert not reference.exists()
    PathGuard([allowed, reference]).check(params_from_json(op, request))
    PathGuard([allowed]).check(
        params_from_json(op, {**request, "exons": str(allowed / "model.tsv")})
    )


def test_1287_audit_download_cannot_follow_an_escaping_partial(tmp_path, monkeypatch):
    from wgsextract_cli.core.panel_reference import MANE_NAME

    allowed = tmp_path / "allowed"
    folder = allowed / "panel"
    folder.mkdir(parents=True)
    monkeypatch.setitem(settings, "reference_library", str(allowed))
    outside = tmp_path / "existing"
    outside.touch()
    try:
        (folder / f"{MANE_NAME}.partial.source").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")
    op = find("health/panel/audit")
    request = {
        "panel": str(allowed / "research.toml"),
        "vcf_input": str(allowed / "sample.vcf"),
        "research_panel": True,
    }
    guard = PathGuard([allowed])
    guard.check(params_from_json(op, request))
    with pytest.raises(RequestError) as error:
        guard.check(params_from_json(op, {**request, "download": True}))
    assert error.value.code == "path_not_allowed"


@pytest.mark.parametrize("activation", ["panel", "flag"])
def test_1429_audit_guards_implicit_gnomad_counts_with_custom_exons(
    tmp_path, monkeypatch, activation
):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    panel = allowed / "research.toml"
    panel.write_text(
        '[calibration]\nmatch_on = ["callable_cds_bp", "gnomad_expected_syn"]\n'
        if activation == "panel"
        else "",
        encoding="utf-8",
    )
    reference = tmp_path / "outside"
    monkeypatch.setitem(settings, "reference_library", str(reference))
    params = params_from_json(
        find("health/panel/audit"),
        {
            "panel": str(panel),
            "vcf_input": str(allowed / "sample.vcf"),
            "exons": str(allowed / "custom.tsv"),
            "research_panel": True,
            "gnomad_expected": activation == "flag",
        },
    )
    with pytest.raises(RequestError) as error:
        PathGuard([allowed]).check(params)
    assert error.value.code == "path_not_allowed"
    PathGuard([allowed, reference]).check(params)


@pytest.mark.xdist_group("server_paths_resources_allowed_daemon")
@pytest.mark.parametrize(
    "relative_path",
    [
        "ybrowse/hg19",
        "genomes/b37.fa.fai",
    ],
)
def test_1186_server_refuses_unauthorized_grch37_ybrowse_paths(
    _resources_allowed_daemon, relative_path
):
    shared_client, shared_root, shared_allowed, shared_config = (
        _resources_allowed_daemon
    )
    case_id = uuid4().hex
    library = shared_allowed / f"lib_{case_id}"
    outside = shared_root / f"outside_{case_id}"
    with contextlib.ExitStack() as stack:
        stack.callback(_remove_path_if_present, outside)
        stack.callback(_remove_path_if_present, library)
        stack.callback(shared_config.write_text, "", encoding="utf-8")
        link = library / relative_path
        link.parent.mkdir(parents=True)
        genomes = library / "genomes"
        genomes.mkdir(exist_ok=True)
        (genomes / "b37.fa").write_bytes(b">Y\nA\n")
        is_directory = relative_path.endswith("/hg19")
        if is_directory:
            outside.mkdir()
        else:
            outside.touch()
        shared_config.write_text("", encoding="utf-8")
        try:
            link.symlink_to(outside, target_is_directory=is_directory)
        except OSError:
            pytest.skip("symlinks are unavailable")
        request = {"dataset": "ybrowse", "ref": str(library), "grch37": True}
        status, body = shared_client.request("POST", "/ops/data/get", request)
        assert (status, body["error"]["code"]) == (403, "path_not_allowed"), body


@pytest.mark.parametrize("op", ["data/get", "annotate/regulatory", "annotate/chain"])
def test_1624_screen_refuses_a_downloads_symlink_outside_the_library(tmp_path, op):
    library = tmp_path / "library"
    library.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (library / "downloads").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")
    request = {"ref": str(library)}
    if op == "data/get":
        request["dataset"] = "regulatory"
    else:
        request["input"] = str(library / "sample.vcf")
    if op == "annotate/chain":
        request["annotations"] = "regulatory"
    params = params_from_json(find(op), request)
    with pytest.raises(RequestError) as error:
        PathGuard([library]).check(params)
    assert error.value.code == "path_not_allowed"


@pytest.mark.parametrize(
    ("op", "receipt", "pairs"),
    [
        ("data/get", False, None),
        ("annotate/gtex", True, None),
        ("annotate/chain", True, None),
        ("data/get", False, "Whole_Blood"),
        ("annotate/chain", True, "Whole_Blood"),
    ],
)
def test_gtex_1662_1669_refuses_track_and_receipt_symlinks_outside_library(
    tmp_path, op, receipt, pairs
):
    from wgsextract_cli.core import gtex_data

    library = tmp_path / "library"
    track = gtex_data.path(str(library), pairs)
    if receipt:
        track = gtex_data.receipt_path(track)
    track.parent.mkdir(parents=True)
    outside = tmp_path / "outside.sqlite"
    outside.touch()
    try:
        track.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")
    request = {"ref": str(library)}
    if pairs:
        request["pairs"] = pairs
    if op == "data/get":
        request["dataset"] = "gtex"
    else:
        request["input"] = str(library / "sample.vcf")
    if op == "annotate/chain":
        request["annotations"] = "gtex"
    with pytest.raises(RequestError) as error:
        PathGuard([library]).check(params_from_json(find(op), request))
    assert error.value.code == "path_not_allowed"


@pytest.mark.parametrize("dataset", ["gtex", "regulatory"])
def test_2009_download_refuses_an_escaping_segment_progress_file(tmp_path, dataset):
    # #2009 review: saving segmented-download progress writes this temporary
    # file, so a link there must not let the download write outside the library.
    from wgsextract_cli.core import gtex_data, regulatory_data

    library = tmp_path / "library"
    table = (
        gtex_data.path(str(library))
        if dataset == "gtex"
        else regulatory_data.path(str(library))
    )
    table.parent.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.touch()
    try:
        table.with_name(f"{table.name}.partial.segments.tmp").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")
    request = {"dataset": dataset, "ref": str(library)}
    PathGuard([library]).check(params_from_json(find("data/check"), request))
    with pytest.raises(RequestError) as error:
        PathGuard([library]).check(params_from_json(find("data/get"), request))
    assert error.value.code == "path_not_allowed"


@pytest.mark.parametrize("op", ["call/impute", "data/get"])
@pytest.mark.parametrize("escape", ["panel-folder", "binary", "marker-path"])
def test_732_imputation_rejects_escaping_panel_paths(tmp_path, op, escape):
    from wgsextract_cli.core import imputation_panel

    library, outside = tmp_path / "library", tmp_path / "outside"
    library.mkdir()
    outside.mkdir()
    panel = imputation_panel.folder(str(library))
    if escape == "panel-folder":
        panel.parent.mkdir(parents=True)
        try:
            panel.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are unavailable")
    else:
        chrom = panel / "chr20"
        (chrom / "bins").mkdir(parents=True)
        if escape == "binary":
            target = outside / "ref.bin"
            target.write_bytes(b"reference")
            try:
                (chrom / "bins" / "ref.bin").symlink_to(target)
            except OSError:
                pytest.skip("symlinks are unavailable")
        else:
            (chrom / ".installed.json").write_text(
                json.dumps({"chunks": [["input", "output", str(outside / "ref.bin")]]}),
                encoding="utf-8",
            )
    request = {"ref": str(library), "chromosomes": "chr20"}
    if op == "call/impute":
        request["vcf_input"] = str(library / "chip.vcf.gz")
    else:
        request["dataset"] = "imputation"
    with pytest.raises(RequestError) as error:
        PathGuard([library]).check(params_from_json(find(op), request))
    assert error.value.code == "path_not_allowed"


@pytest.mark.parametrize(
    ("op", "params"),
    [
        ("reads/merge", {"inputs": ["{home}/a.bam"] * 2, "output": "~/m.bam"}),
        (
            "reads/convert",
            {"to": "fastq", "input": "{home}/a.bam", "r1": "~/r1.fq", "r2": "r2.fq"},
        ),
        ("reads/extract", {"input": "{home}/a.bam", "region": "~/t.bed"}),
        (
            "call/small",
            {
                "caller": "deepvariant",
                "input": "{home}/a.bam",
                "region": "chr1 ~/t.bed",
            },
        ),
    ],
)
def test_path_guard_refuses_home_relative_file_names_in_text_fields(
    tmp_path, monkeypatch, op, params
):
    # PR #458 re-review: the guard approved ~/m.bam as the home folder's, but
    # the command used it literally: a `~` folder in the working folder.
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    request = {
        k: [v.format(home=tmp_path) for v in value]
        if isinstance(value, list)
        else value.format(home=tmp_path)
        for k, value in params.items()
    }
    with pytest.raises(RequestError, match="not ~") as refused:
        PathGuard([tmp_path]).check(params_from_json(find(op), request))
    assert refused.value.code == "usage"


@pytest.mark.xdist_group("server_paths_resources_allowed_daemon")
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("reference_library", "outside"),
        ("reference_fasta", "outside/genomes/hg38.fa"),
    ],
)
def test_a_library_list_request_checks_the_library_it_falls_back_to(
    _resources_allowed_daemon, monkeypatch, key, value
):
    # #478: with no ref, the configured FASTA's library (else the configured
    # library) is the one read, so it must be an allowed folder too.
    from wgsextract_cli.core.config import settings

    shared_client, shared_root, shared_allowed, shared_config = (
        _resources_allowed_daemon
    )
    case_id = uuid4().hex
    case_work = shared_allowed / f"work_{case_id}"
    case_outside_root = shared_root / f"case_{case_id}"
    with contextlib.ExitStack() as stack:
        stack.callback(_remove_path_if_present, case_outside_root)
        stack.callback(_remove_path_if_present, case_work)
        stack.callback(shared_config.write_text, "", encoding="utf-8")
        case_work.mkdir()
        fasta = case_outside_root / "outside" / "genomes" / "hg38.fa"
        fasta.parent.mkdir(parents=True)
        fasta.write_bytes(b">chr1\nA\n")
        # The FASTA's library comes first, even when reference_library is allowed.
        monkeypatch.setitem(settings, "reference_library", str(case_work))
        monkeypatch.setitem(settings, key, str(case_outside_root / value))
        config_lines = [f"reference_library = {json.dumps(str(case_work))}"]
        if key == "reference_library":
            config_lines = [
                f"reference_library = {json.dumps(str(case_outside_root / value))}"
            ]
        else:
            config_lines.append(f"{key} = {json.dumps(str(case_outside_root / value))}")
        shared_config.write_text("\n".join(config_lines) + "\n", encoding="utf-8")
        status, body = shared_client.request("POST", "/ops/ref/list", {})
        assert (status, body["error"]["code"]) == (403, "path_not_allowed"), body
        status, body = shared_client.request(
            "POST", "/ops/ref/list", {"ref": str(case_work)}
        )
        assert status == 202, body
        # Await completion before ExitStack resets shared_config and removes trees.
        shared_client.events(body["id"])


@pytest.mark.parametrize(
    ("op", "extra"),
    [
        ("data/get", {"dataset": "clinvar"}),
        ("ref/status", {}),
        ("ref/list", {}),
    ],
)
def test_params_from_json_rejects_a_fasta_named_through_dotdot(tmp_path, op, extra):
    # PR #499 review: a request spelled this way could bypass the guard when
    # the command collapsed the `..` and read the library above genomes.
    fasta = tmp_path / "lib" / "genomes" / "absent" / ".." / "x.fa"
    with pytest.raises(
        RequestError, match=r"'ref' must not contain a '\.\.' component"
    ):
        params_from_json(find(op), {**extra, "ref": str(fasta)})


def test_a_library_list_request_checks_a_configured_fasta_link(
    tmp_path, work, monkeypatch
):
    # PR #499 review: with no ref, the configured FASTA is read too; a link
    # in an allowed library to a FASTA elsewhere must be refused.
    from wgsextract_cli.core.config import settings

    outside = tmp_path / "outside.fa"
    outside.write_bytes(b">chr1\nA\n")
    (work / "genomes").mkdir()
    link = work / "genomes" / "hg38.fa"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symbolic links need privileges here")
    monkeypatch.setitem(settings, "reference_fasta", str(link))
    with pytest.raises(RequestError, match="outside the folders"):
        PathGuard([work]).check(find("ref/list").params())
    PathGuard([work, outside]).check(find("ref/list").params())


def test_path_guard_checks_the_library_hla_typing_builds_its_index_in(tmp_path):
    # #478: without --hla-index, `health hla` builds its T1K index in the
    # reference library above a <library>/genomes FASTA, so that library must
    # be allowed; an explicit index needs no library.
    genomes = tmp_path / "library" / "genomes"
    genomes.mkdir(parents=True)
    fasta = genomes / "hg38.fa"
    fasta.write_bytes(b">chr1\nA\n")
    request = {"input": str(genomes / "a.bam"), "ref": str(fasta)}
    with pytest.raises(RequestError) as refused:
        PathGuard([genomes]).check(params_from_json(find("health/hla"), request))
    assert refused.value.code == "path_not_allowed"
    PathGuard([genomes]).check(
        params_from_json(
            find("health/hla"), {**request, "hla_index": str(genomes / "i.fa")}
        )
    )
    PathGuard([tmp_path / "library"]).check(
        params_from_json(find("health/hla"), request)
    )


def test_path_guard_checks_where_hla_typing_would_build_its_index(
    tmp_path, monkeypatch
):
    # PR #492 review: the guard checked the library, not the index folder
    # hla_index() picks, so a symlinked <library>/ref sent the build outside;
    # and a ref filled from config was not checked at all.
    library = tmp_path / "library"
    (library / "genomes").mkdir(parents=True)
    fasta = library / "genomes" / "hg38.fa"
    fasta.write_bytes(b">chr1\nA\n")
    request = {"input": str(library / "a.bam"), "ref": str(fasta)}
    PathGuard([library]).check(params_from_json(find("health/hla"), request))

    monkeypatch.setitem(settings, "reference_fasta", str(fasta))
    without_ref = {"input": str(library / "a.bam")}
    with pytest.raises(RequestError) as refused:
        PathGuard([library / "genomes"]).check(
            params_from_json(find("health/hla"), without_ref)
        )
    assert refused.value.code == "path_not_allowed"

    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (library / "downloads").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("can't create symlinks here")
    with pytest.raises(RequestError) as refused:
        PathGuard([library]).check(params_from_json(find("health/hla"), request))
    assert refused.value.code == "path_not_allowed"


@pytest.mark.parametrize("target", ["outside", "inside"])
def test_2247_download_review_refuses_a_linked_mirror_staging_file(tmp_path, target):
    # #2247: a mirror resumes by truncating <dest>.mirror/assembled, so a link
    # there must be refused before the reviewed plan can be approved.
    from wgsextract_cli.core.ref_library.layout import downloads_dir
    from wgsextract_cli.server.job_rerun_plan import public_download_plan

    library = tmp_path / "library"
    staging = downloads_dir(library) / "alphamissense_hg38.tsv.gz.mirror"
    staging.mkdir(parents=True)
    external = (tmp_path if target == "outside" else library) / "external.tsv"
    external.write_bytes(b"external data")
    try:
        (staging / "assembled").symlink_to(external)
    except OSError:
        pytest.skip("symlinks are unavailable")
    params = params_from_json(
        find("data/get"), {"dataset": "alphamissense", "ref": str(library)}
    )
    with pytest.raises(RequestError) as error:
        public_download_plan(params, PathGuard([library]))
    assert error.value.code == "path_not_allowed"
    assert external.read_bytes() == b"external data"
