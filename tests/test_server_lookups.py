"""Focused server lookups regressions."""

import contextlib
import errno
import gzip
import importlib.util
import io
import itertools
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.parse
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests import server_preflight_helpers
from tests.server_helpers import Client, Mcp, _serve, ensure_wgsextractd_binary
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.server import plan_helper, queries
from wgsextract_cli.server.path_guard import PathGuard, RequestError

_WORK_SEQ = itertools.count(1)


@pytest.fixture(scope="module")
def _shared_daemon_bin(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Path]:
    """Compile or locate wgsextractd once per pytest session across xdist workers."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "server-lookups-daemon")
    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    cached_bin = cache_dir / binary_name
    if not cached_bin.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(cached_bin) + ".lock"):
            if not cached_bin.is_file():
                built = ensure_wgsextractd_binary()
                staging = cache_dir / f"{binary_name}.{os.getpid()}.tmp"
                shutil.copy2(built, staging)
                os.replace(staging, cached_bin)
    prev_env = os.environ.get("WGSE_DAEMON_BIN")
    prev_cached = server_preflight_helpers._CACHED_DAEMON
    os.environ["WGSE_DAEMON_BIN"] = str(cached_bin)
    server_preflight_helpers._CACHED_DAEMON = cached_bin
    try:
        yield cached_bin
    finally:
        if prev_env is None:
            os.environ.pop("WGSE_DAEMON_BIN", None)
        else:
            os.environ["WGSE_DAEMON_BIN"] = prev_env
        server_preflight_helpers._CACHED_DAEMON = prev_cached


@pytest.fixture(scope="module")
def _lookup_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Shared allowed root for module-scoped HTTP/MCP lookup servers."""
    return tmp_path_factory.mktemp("lookup_allowed")


@pytest.fixture(scope="module")
def _lookup_http(
    tmp_path_factory: pytest.TempPathFactory,
    _lookup_root: Path,
    _shared_daemon_bin: Path,
) -> Iterator[Client]:
    """Reuse one wgsextractd HTTP server across stateless lookup tests."""
    del _shared_daemon_bin
    with _serve(
        tmp_path_factory.mktemp("lookup_http_state"), [_lookup_root]
    ) as http_client:
        yield http_client


@pytest.fixture(scope="module")
def _lookup_mcp(_lookup_root: Path, _shared_daemon_bin: Path) -> Iterator[Mcp]:
    """Reuse one read-only MCP server (no --allow-jobs) across lookup tests."""
    del _shared_daemon_bin
    mcp = Mcp("--allow", str(_lookup_root))
    try:
        yield mcp
    finally:
        assert mcp.close() == 0


@pytest.fixture
def work(_lookup_root: Path) -> Path:
    """Per-test isolated directory inside the shared allowed root."""
    folder = _lookup_root / f"case-{next(_WORK_SEQ)}"
    folder.mkdir()
    return folder


@pytest.fixture
def client(_lookup_http: Client) -> Client:
    return _lookup_http


def test_1711_large_lookup_document_and_nul_path_are_rejected(client, work):
    manifest = work / "large.manifest.json"
    with manifest.open("wb") as stream:
        stream.truncate(16 * 1024 * 1024 + 1)
    for path, expected in (
        (str(manifest), (413, "too_large")),
        (f"{manifest}\0", (400, "usage")),
    ):
        status, body = client.request(
            "GET", "/manifest?" + urllib.parse.urlencode({"path": path})
        )
        assert (status, body["error"]["code"]) == expected


@pytest.mark.parametrize("bound", ["rows", "time", "sql"])
def test_1711_sparse_variant_search_stops_at_scan_budget(work, monkeypatch, bound):
    params = {"rsid": "rs999"}
    if bound == "sql":
        path = work / "variants.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE variants (rsid TEXT)")
            db.executemany("INSERT INTO variants VALUES (?)", [("rs1",)] * 300)
        monkeypatch.setattr(queries, "MAX_SQL_STEPS", 1000)
    else:
        path = work / "variants.tsv"
        path.write_text("rsid\n" + "rs1\n" * 10, encoding="utf-8")
        if bound == "rows":
            monkeypatch.setattr(queries, "MAX_SCAN_ROWS", 5)
        else:
            ticks = iter([100.0, 101.0, 111.0])
            monkeypatch.setattr(queries, "monotonic", lambda: next(ticks))
    with pytest.raises(RequestError) as refused:
        queries.QUERIES["query_variants"].run(
            PathGuard([work]), {"path": str(path), **params}
        )
    assert (refused.value.status, refused.value.code) == (400, "query_limit")


@pytest.mark.parametrize("action", ["lookup", "run_lookup"])
@pytest.mark.parametrize("failure_stage", ["query", "context", "config"])
def test_1711_unexpected_lookup_errors_do_not_expose_exception_text(
    work,
    monkeypatch,
    capsys,
    action,
    failure_stage,
):
    path = work / "sample.manifest.json"
    path.write_text("{}", encoding="utf-8")
    secret = "File is not a zip file"
    real_open = queries.open_lookup_file

    def failing_open(value, *args, **kwargs):
        if os.fspath(value) == str(path):
            # A real parser failure, rather than a mocked exception.
            return zipfile.ZipFile(value)
        return real_open(value, *args, **kwargs)

    context = {"allowed": [str(work)]}
    if failure_stage == "query":
        monkeypatch.setattr(queries, "open_lookup_file", failing_open)
    elif failure_stage == "context":
        monkeypatch.setattr(
            plan_helper, "parse_context", lambda _context: zipfile.ZipFile(path)
        )
    else:
        context["config_path"] = str(path)
        monkeypatch.setattr(
            plan_helper, "use_config", lambda *args, **kwargs: zipfile.ZipFile(path)
        )
    reply = plan_helper.handle_request(
        {
            "action": action,
            "name": "read_manifest",
            "args": {"path": str(path)},
            "context": context,
        }
    )
    assert reply["ok"] is False
    assert (reply["error"]["status"], reply["error"]["code"]) == (500, "internal")
    assert secret not in json.dumps(reply)

    diagnostics = capsys.readouterr().err
    expected = secret if failure_stage == "query" else "lookup configuration failed"
    assert diagnostics.splitlines() == [f"preflight lookup: BadZipFile: {expected}"]


@pytest.mark.parametrize("folder_name", ["O'Brien WGS", "WGS (Jane Doe)"])
@pytest.mark.parametrize("mode", ["one-shot", "warm"])
def test_lookup_config_error_omits_workspace_folder(work, capsys, folder_name, mode):
    workspace = work / folder_name
    workspace.mkdir()
    config = workspace / "config.toml"
    config.write_text("[unclosed\n", encoding="utf-8")
    path = work / "elsewhere" / "sample.manifest.json"
    path.parent.mkdir()
    path.write_text("{}", encoding="utf-8")
    request = {
        "action": "lookup" if mode == "one-shot" else "run_lookup",
        "name": "read_manifest",
        "args": {"path": str(path)},
        "context": {
            "allowed": [str(work)],
            **(
                {"config_path": str(config)}
                if mode == "one-shot"
                else {"workspace_dir": str(workspace)}
            ),
        },
    }
    stdin = io.StringIO(json.dumps(request) + "\n")
    stdout = io.StringIO()
    if mode == "warm":
        plan_helper.run_serve_loop(stdin, stdout)
    else:
        plan_helper.run_stream(stdin, stdout)
    reply = json.loads(stdout.getvalue().splitlines()[-1])
    assert reply == {
        "ok": False,
        "error": {"status": 500, "code": "internal", "message": "Lookup failed."},
    }
    assert capsys.readouterr().err.splitlines() == [
        "preflight lookup: WGSExtractError: lookup configuration failed"
    ]


def test_lookup_oserror_diagnostic_omits_filename(work, monkeypatch, capsys):
    path = work / "sample.manifest.json"

    def failing_lookup(*args):
        raise PermissionError(errno.EACCES, "Permission denied", "Bo")

    monkeypatch.setitem(
        plan_helper._ACTION_HANDLERS, plan_helper.ACTION_LOOKUP, failing_lookup
    )
    reply = plan_helper.handle_request(
        {
            "action": "lookup",
            "name": "read_manifest",
            "args": {"path": str(path)},
            "context": {"allowed": [str(work)]},
        }
    )
    assert reply == {
        "ok": False,
        "error": {"status": 500, "code": "internal", "message": "Lookup failed."},
    }
    assert capsys.readouterr().err.splitlines() == [
        "preflight lookup: PermissionError: Permission denied"
    ]


def _pharmcat_run(sample: Path, folder: Path) -> None:
    """A `health pgx` manifest in ``sample`` whose phenotypes are in ``folder``."""
    phenotypes = {
        "geneReports": {
            "CYP2C19": {
                "recommendationDiplotypes": [
                    {
                        "allele1": {"name": "*1"},
                        "allele2": {"name": "*17"},
                        "phenotypes": ["Rapid Metabolizer"],
                    }
                ]
            }
        }
    }
    evidence = folder / "HG002.phenotype.json"
    evidence.write_text(json.dumps(phenotypes), encoding="utf-8")
    manifest = sample / "HG002.phenotype.manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "wgsextract.result/1",
                "command": "health pgx",
                "status": "ok",
                "exit_code": 0,
                "inputs": [{"path": str(sample / "HG002.vcf.gz"), "role": "input"}],
                "outputs": [{"path": str(evidence), "role": "pharmcat_phenotypes"}],
                "manifest": str(manifest),
                "provenance": {"finished": "2025-01-01T00:00:00+00:00"},
            }
        ),
        encoding="utf-8",
    )


_TABLE_HEADER = """##fileformat=VCFv4.2
##contig=<ID=chr1,length=1000>
##contig=<ID=chr2,length=1000>
##INFO=<ID=CLNSIG,Number=.,Type=String,Description="ClinVar significance">
##INFO=<ID=WGSE_CONF,Number=A,Type=String,Description="Confidence">
##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence annotations from Ensembl VEP. Format: Allele|Consequence|IMPACT|SYMBOL|Feature|Protein_position|DOMAINS">
##INFO=<ID=GNOMAD_POPMAX_AF,Number=A,Type=Float,Description="Group maximum AF">
##INFO=<ID=GNOMAD_NHOMALT,Number=A,Type=Integer,Description="Homozygote count">
##INFO=<ID=GNOMAD_FAF95,Number=A,Type=Float,Description="Group maximum FAF95">
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
##FORMAT=<ID=PS,Number=1,Type=Integer,Description="Phase set">
##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1
"""
# (chrom, pos, id, ref, alt, gene, ClinVar, confidence)
_TABLE_RECORDS = [
    ("chr1", 100, "rs1", "A", "G", "GENEA", "Pathogenic", "high"),
    ("chr1", 200, "rs2", "C", "T", "GENEA", "Likely_pathogenic", "moderate"),
    ("chr1", 300, "rs22", "G", "A", "GENEB", "Benign", "low"),
    ("chr1", 400, "rs4", "T", "C", "GENEB", "Pathogenic/Likely_pathogenic", "high"),
    ("chr2", 50, "rs5", "A", "T", "GENEC", None, "high"),
]


@pytest.fixture(scope="module")
def _variant_tables_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, Path]:
    from tests.cli_helpers import run_wgsextract
    from tests.htslib_helpers import bgzip_index

    has_pyarrow = bool(importlib.util.find_spec("pyarrow"))
    expected_names = ["sample_variants.sqlite", "sample_variants.tsv"]
    if has_pyarrow:
        expected_names.append("sample_variants.parquet")

    cache_dir = shared_basetemp_cache(tmp_path_factory, "server-lookups-tables")
    entry = cache_dir / ("with-parquet" if has_pyarrow else "no-parquet")

    def _ready(root: Path) -> bool:
        return (root / "complete").is_file() and all(
            (root / name).is_file() for name in expected_names
        )

    if not _ready(entry):
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not _ready(entry):
                staging = cache_dir / f"{entry.name}.{os.getpid()}.staging"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    lines = [
                        "\t".join(
                            [
                                chrom,
                                str(pos),
                                rsid,
                                ref,
                                alt,
                                "50",
                                "PASS",
                                ";".join(
                                    ([f"CLNSIG={clnsig}"] if clnsig else [])
                                    + [
                                        f"WGSE_CONF={conf}",
                                        f"CSQ={alt}|missense_variant|MODERATE|{gene}|"
                                        + (
                                            "ENST4|4-5/80|Pfam:PF1"
                                            if rsid == "rs4"
                                            else ""
                                        ),
                                    ]
                                    + (
                                        [
                                            "GNOMAD_POPMAX_AF=0.125",
                                            "GNOMAD_NHOMALT=0",
                                            "GNOMAD_FAF95=0",
                                        ]
                                        if rsid == "rs4"
                                        else []
                                    )
                                ),
                                "GT:PS:AD" if rsid == "rs4" else "GT",
                                "0|1:350:14,6" if rsid == "rs4" else "0/1",
                            ]
                        )  # fmt: skip
                        for chrom, pos, rsid, ref, alt, gene, clnsig, conf in _TABLE_RECORDS
                    ]
                    plain = staging / "sample.vcf"
                    plain.write_text(
                        _TABLE_HEADER + "\n".join(lines) + "\n", encoding="utf-8"
                    )
                    vcf = bgzip_index(plain)
                    run_wgsextract(
                        "vcf", "export", "--vcf-input", vcf, "--outdir", str(staging)
                    )
                    if has_pyarrow:
                        run_wgsextract(
                            "vcf", "export", "--vcf-input", vcf, "--outdir", str(staging),
                            "--no-sqlite", "--format", "parquet",
                        )  # fmt: skip
                    (staging / "complete").touch()
                    if entry.exists():
                        shutil.rmtree(entry)
                    staging.rename(entry)
                except BaseException:
                    if staging.exists():
                        shutil.rmtree(staging, ignore_errors=True)
                    raise

    tables = {
        "sqlite": entry / "sample_variants.sqlite",
        "tsv": entry / "sample_variants.tsv",
    }
    if has_pyarrow:
        tables["parquet"] = entry / "sample_variants.parquet"
    return tables


@pytest.fixture
def variant_tables(
    work: Path, _variant_tables_template: dict[str, Path]
) -> dict[str, Path]:
    copied: dict[str, Path] = {}
    for kind, src in _variant_tables_template.items():
        dst = work / src.name
        shutil.copy2(src, dst)
        copied[kind] = dst
    return copied


@pytest.mark.parametrize("through_link", [False, True])
def test_a_server_report_reads_no_evidence_outside_the_allowed_folders(
    tmp_path, work, client, through_link
):
    # #351 phase 2 security review: report reads the outputs earlier runs'
    # manifests list, wherever they are, so a manifest in an allowed folder
    # could lead a server job to any file. Review of #486: an allowed folder
    # named through a symlink must still count as inside.
    allowed = work
    if through_link:
        allowed = tmp_path / "link"
        try:
            allowed.symlink_to(work, target_is_directory=True)
        except OSError:
            pytest.skip("can't create symlinks here")
    sample = allowed / "HG002"
    sample.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    def genes(job: dict[str, Any]) -> set[str]:
        assert job["status"] == "succeeded", job
        (document,) = (
            o["path"] for o in job["result"]["outputs"] if o["path"].endswith(".json")
        )
        section = json.loads(Path(document).read_text(encoding="utf-8"))["sections"][
            "pharmacogenomics"
        ]
        return {f["gene"] for f in section["findings"]}

    def over_http(http: Client) -> set[str]:
        body = {"workspace": str(sample)}
        return genes(http.request("POST", "/ops/report/make?wait=120", body)[1])

    http_ctx = (
        _serve(tmp_path, [allowed]) if through_link else contextlib.nullcontext(client)
    )
    with http_ctx as http:
        _pharmcat_run(sample, sample)
        assert over_http(http) == {"CYP2C19"}
        _pharmcat_run(sample, outside)
        assert over_http(http) == set()
    mcp = Mcp("--allow", str(allowed), "--allow-jobs")

    def over_mcp() -> set[str]:
        started = mcp.call("report_make", workspace=str(sample))["structuredContent"]
        job = mcp.call("job_status", job_id=started["id"], wait_seconds=120)
        return genes(job["structuredContent"])

    try:
        assert over_mcp() == set()
        _pharmcat_run(sample, sample)
        assert over_mcp() == {"CYP2C19"}
    finally:
        returncode = mcp.close()
    assert returncode == 0


def test_a_server_report_never_touches_a_refused_recorded_path(
    tmp_path, work, monkeypatch
):
    # Review of #486: report checked that a recorded output existed before
    # asking the read scope, so a manifest naming a UNC path made a server
    # job connect to that host (sending this user's credentials on Windows).
    from tests.cli_helpers import run_wgsextract
    from wgsextract_cli.core import read_scope

    sample = work / "HG002"
    sample.mkdir()
    share = "//host/share"
    for command, role, name in (
        ("health pgx", "pharmcat_phenotypes", "HG002.phenotype.json"),
        ("microarray make", "combined_kit", "HG002_CombinedKit.txt"),
    ):
        manifest = sample / f"{name}.manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema": "wgsextract.result/1",
                    "command": command,
                    "status": "ok",
                    "exit_code": 0,
                    "outputs": [{"path": f"{share}/{name}", "role": role}],
                    "manifest": str(manifest),
                    "provenance": {"finished": "2025-01-01T00:00:00+00:00"},
                }
            ),
            encoding="utf-8",
        )
    probed: list[str] = []
    stat = os.stat

    def spy(path: Any, *args: Any, **kwargs: Any) -> Any:
        if os.fspath(path).replace("\\", "/").startswith(share):
            probed.append(os.fspath(path))
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", spy)
    with read_scope.limited_to(PathGuard([work]).allows):
        run_wgsextract("report", "make", "--workspace", str(sample))
    assert probed == []
    report = json.loads(
        (sample / "HG002_personal_report.json").read_text(encoding="utf-8")
    )
    assert report["sections"]["pharmacogenomics"]["findings"] == []
    assert [f["exists"] for f in report["sections"]["microarray"]["files"]] == [False]


@pytest.mark.parametrize("kind", ["sqlite", "tsv", "parquet"])
def test_variant_lookups_filter_and_page_every_table_format(
    tmp_path, work, client, variant_tables, kind
):
    if kind not in variant_tables:
        pytest.skip("pyarrow not installed")
    table = variant_tables[kind]

    def lookup(**query: Any) -> tuple[int, Any]:
        text = urllib.parse.urlencode({"path": str(table), **query})
        return client.request("GET", f"/variants?{text}")

    def positions(**query: Any) -> list[tuple[str, int]]:
        status, answer = lookup(**query)
        assert status == 200, answer
        return [(row["chrom"], row["pos"]) for row in answer["rows"]]

    assert positions(gene="GENEA") == [("chr1", 100), ("chr1", 200)]
    # rs2 is not rs22.
    assert positions(rsid="rs2") == [("chr1", 200)]
    assert positions(region="chr1:150-350") == [("chr1", 200), ("chr1", 300)]
    assert positions(region="chr1:300") == [("chr1", 300)]
    assert positions(region="chr2") == [("chr2", 50)]
    assert positions(clinvar="likely_pathogenic") == [("chr1", 200), ("chr1", 400)]
    assert positions(min_confidence="moderate", gene="GENEB") == [("chr1", 400)]
    status, answer = lookup(gene="GENEB", columns="pos,clinvar_significance")
    assert answer["rows"] == [
        {"pos": 300, "clinvar_significance": "Benign"},
        {"pos": 400, "clinvar_significance": "Pathogenic/Likely_pathogenic"},
    ]

    # Review of #351 PR B: OpenAPI clients repeat array parameters, and
    # a region past SQLite's integers was a 500.
    status, answer = client.request(
        "GET",
        f"/variants?path={urllib.parse.quote(str(table))}&rsid=rs4"
        "&columns=pos&columns=gene",
    )
    assert answer["rows"] == [{"pos": 400, "gene": "GENEB"}]
    assert positions(region=f"chr1:{10**20}-{10**21}") == []

    pages: list[list[int]] = []
    cursor = ""
    while cursor is not None:
        status, answer = lookup(limit=2, **({"cursor": cursor} if cursor else {}))
        pages.append([row["pos"] for row in answer["rows"]])
        cursor = answer["next_cursor"]
    assert pages == [[100, 200], [300, 400], [50]]
    status, answer = lookup(gene="GENEB", limit=1)
    assert [row["pos"] for row in answer["rows"]] == [300]
    status, answer = lookup(gene="GENEB", limit=1, cursor=answer["next_cursor"])
    assert ([row["pos"] for row in answer["rows"]], answer["next_cursor"]) == (
        [400],
        None,
    )

    # Review of #487: an empty start or end, a non-ASCII digit and a
    # cursor past SQLite's integers were 500s.
    for bad in (
        {"limit": 0}, {"rsid": "2"}, {"region": "chr1:9-1"}, {"x": 1},
        {"region": "chr1:,"}, {"region": "chr1:1-,"}, {"cursor": "\u00b2"},
        {"cursor": str(2**63)}, {"cursor": "-1"},
    ):  # fmt: skip
        if kind != "sqlite" and "cursor" not in bad:
            continue
        status, answer = lookup(**bad)
        assert (status, answer["error"]["code"]) == (400, "usage"), bad
    outside = tmp_path / table.name
    shutil.copy2(table, outside)
    status, answer = client.request(
        "GET", f"/variants?{urllib.parse.urlencode({'path': str(outside)})}"
    )
    assert (status, answer["error"]["code"]) == (403, "path_not_allowed")


def test_unreadable_variant_tables_are_refused_not_failed(
    work, client, variant_tables, monkeypatch
):
    # Review of #351 PR B: a truncated download and a missing pyarrow were
    # internal errors (500) instead of saying what's wrong.
    whole = gzip.compress(variant_tables["tsv"].read_bytes() * 200)
    truncated = work / "cut_variants.tsv.gz"
    truncated.write_bytes(whole[: len(whole) // 2])
    text = urllib.parse.urlencode({"path": str(truncated), "limit": 1000})
    status, answer = client.request("GET", f"/variants?{text}")
    assert (status, answer["error"]["code"]) == (400, "usage"), truncated
    parquet = work / "sample_variants.parquet"
    parquet.touch()
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", None)
    with pytest.raises(RequestError) as refused:
        queries.QUERIES["query_variants"].run(
            PathGuard([work]), {"path": str(parquet), "limit": 1000}
        )
    assert (refused.value.status, refused.value.code) == (400, "usage")
    assert "pyarrow" in str(refused.value)


def test_1209_corrupt_parquet_returns_a_client_error(client, work):
    pytest.importorskip("pyarrow.parquet")
    parquet = work / "broken_variants.parquet"
    parquet.write_bytes(b"not a parquet file")
    query = urllib.parse.urlencode({"path": str(parquet)})
    status, answer = client.request("GET", f"/variants?{query}")
    assert (status, answer["error"]["code"]) == (400, "usage")


def test_1209_parquet_reads_requested_and_filter_columns_only(client, work):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    parquet = work / "sample_variants.parquet"
    # This timestamp is valid in Arrow but outside Python datetime's range.
    pq.write_table(
        pa.table(
            {
                "chrom": ["chr1", "chr2"],
                "pos": [42, 84],
                "not_requested": pa.array([10**13, 10**13], type=pa.timestamp("s")),
            }
        ),
        parquet,
    )
    query = urllib.parse.urlencode(
        {"path": str(parquet), "columns": "pos,gene", "region": "chr1:42"}
    )
    status, answer = client.request("GET", f"/variants?{query}")
    assert status == 200
    assert answer["rows"] == [{"pos": 42}]


def test_report_lookup_reads_a_samples_newest_report(tmp_path, work, client):
    from tests.cli_helpers import run_wgsextract

    sample = work / "HG002"
    sample.mkdir()
    _pharmcat_run(sample, sample)
    run_wgsextract("report", "make", "--workspace", str(sample))
    outside = tmp_path / "outside"
    outside.mkdir()

    def lookup(path: Path, **query: Any) -> tuple[int, Any]:
        text = urllib.parse.urlencode({"path": str(path), **query})
        return client.request("GET", f"/report?{text}")

    status, answer = lookup(sample)
    assert status == 200, answer
    assert answer["sample"]["name"] == "HG002" and answer["disclaimer"]
    overview = answer["sections"]["pharmacogenomics"]
    assert overview["summary"] and "findings" not in overview
    status, answer = lookup(sample, section="pharmacogenomics")
    assert [f["gene"] for f in answer["findings"]] == ["CYP2C19"]
    assert lookup(sample, section="nope")[0] == 400
    assert lookup(work)[1]["error"]["code"] == "no_report"
    assert lookup(outside)[1]["error"]["code"] == "path_not_allowed"

    # Review of #487: a dangling report link was a 500; it is skipped.
    try:
        (sample / "HG004_personal_report.json").symlink_to(work / "gone.json")
    except OSError:
        pass
    else:
        status, answer = lookup(sample)
        assert (status, answer["sample"]["name"]) == (200, "HG002"), answer

    # Review of #487: a report whose sections aren't a mapping was a 500.
    report = sample / "HG002_personal_report.json"
    broken = work / "broken_personal_report.json"
    for sections in (["pharmacogenomics"], {"pgx": "text"}):
        document = json.loads(report.read_text(encoding="utf-8"))
        broken.write_text(
            json.dumps({**document, "sections": sections}), encoding="utf-8"
        )
        status, answer = lookup(broken)
        assert (status, answer["error"]["code"]) == (400, "usage"), sections

    # A newer report reached through a link must still be inside.
    report = sample / "HG002_personal_report.json"
    elsewhere = outside / "HG003_personal_report.json"
    shutil.copy2(report, elsewhere)
    try:
        (sample / elsewhere.name).symlink_to(elsewhere)
    except OSError:
        return
    os.utime(elsewhere, (time.time() + 60, time.time() + 60))
    status, answer = lookup(sample)
    assert (status, answer["error"]["code"]) == (403, "path_not_allowed")


def test_a_lookup_refuses_a_boolean_it_cannot_read(work, client):
    # Review of #487: full=maybe quietly meant false.
    manifest = work / "snps.vcf.manifest.json"
    for value in ("maybe", "2", "Yes", "0"):
        text = urllib.parse.urlencode({"path": str(manifest), "full": value})
        status, answer = client.request("GET", f"/manifest?{text}")
        # A readable value gets as far as looking for the (absent) file.
        expected = (400, "usage") if value in ("maybe", "2") else (404,)
        assert (status, answer["error"]["code"])[: len(expected)] == expected


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX permissions that bind the user",
)
def test_an_unreadable_variant_database_is_a_usage_error(work, client, variant_tables):
    # Review of #487: opening it raised outside the error handling (a 500).
    db = work / "locked_variants.sqlite"
    shutil.copy2(variant_tables["sqlite"], db)
    db.chmod(0)
    try:
        text = urllib.parse.urlencode({"path": str(db)})
        status, answer = client.request("GET", f"/variants?{text}")
    finally:
        db.chmod(0o600)
    assert (status, answer["error"]["code"]) == (400, "usage"), answer


def test_a_blob_in_a_variant_database_is_returned_as_text(
    work, client, _lookup_mcp, variant_tables
):
    # Review of #487: SQLite stores any type in any column; a BLOB made the
    # MCP query_variants call hang with no reply, and HTTP fail.
    db = work / "blob_variants.sqlite"
    shutil.copy2(variant_tables["sqlite"], db)
    with contextlib.closing(sqlite3.connect(db)) as con, con:
        con.execute("UPDATE variants SET gene = ? WHERE rsid = 'rs4'", (b"GENEB",))
    result = _lookup_mcp.call("query_variants", path=str(db), rsid="rs4")
    assert result["isError"] is False
    assert [r["gene"] for r in result["structuredContent"]["rows"]] == ["GENEB"]
    text = urllib.parse.urlencode({"path": str(db), "rsid": "rs4"})
    status, answer = client.request("GET", f"/variants?{text}")
    assert (status, [r["gene"] for r in answer["rows"]]) == (200, ["GENEB"])


def test_mcp_offers_lookups_without_allow_jobs(tmp_path, _lookup_mcp, variant_tables):
    tools = {
        t["name"]: t for t in _lookup_mcp.request("tools/list", {})["result"]["tools"]
    }
    for name in ("read_manifest", "query_variants", "report_section"):
        assert tools[name]["annotations"]["readOnlyHint"] is True
    result = _lookup_mcp.call(
        "query_variants", path=str(variant_tables["sqlite"]), rsid="rs4"
    )
    assert result["isError"] is False
    assert [r["gene"] for r in result["structuredContent"]["rows"]] == ["GENEB"]
    result = _lookup_mcp.call(
        "query_variants", path=str(variant_tables["tsv"]), limit="2"
    )
    assert result["structuredContent"]["error"]["code"] == "usage"
    result = _lookup_mcp.call("report_section", path=str(tmp_path))
    assert result["structuredContent"]["error"]["code"] == "path_not_allowed"


def test_1623_variant_faf95_and_other_allele_annotations_are_queryable(
    client, _lookup_mcp, variant_tables
):
    expected = {
        "phase_set": "350",
        "alt_fraction": 0.3,
        "transcript_id": "ENST4",
        "gnomad_popmax_af": 0.125,
        "gnomad_nhomalt": 0,
        "gnomad_faf95": 0.0,
    }
    path = str(variant_tables["tsv"])
    query = urllib.parse.urlencode(
        {"path": path, "rsid": "rs4", "columns": ",".join(expected)}
    )
    status, answer = client.request("GET", f"/variants?{query}")
    assert status == 200, answer
    assert answer["rows"] == [expected]
    result = _lookup_mcp.call(
        "query_variants",
        path=str(variant_tables["sqlite"]),
        rsid="rs4",
        columns=list(expected),
    )
    assert result["structuredContent"]["rows"] == [expected]


def test_1622_protein_columns_are_typed_and_older_tables_are_readable(
    work, client, _lookup_mcp, variant_tables
):
    expected = {
        "gnomad_faf95": 0.0,
        "protein_position": 4,
        "protein_position_end": 5,
        "domains": "Pfam:PF1",
    }
    legacy = work / "legacy_variants.sqlite"
    with contextlib.closing(sqlite3.connect(legacy)) as db, db:
        db.execute("CREATE TABLE variants (pos INTEGER)")
        db.execute("INSERT INTO variants VALUES (400)")
    columns = ",".join(["pos", *expected])
    for path in [*variant_tables.values(), legacy]:
        query = urllib.parse.urlencode({"path": str(path), "columns": columns})
        status, answer = client.request("GET", f"/variants?{query}")
        assert status == 200, answer
        row = next(row for row in answer["rows"] if row["pos"] == 400)
        assert row == ({"pos": 400} if path == legacy else {"pos": 400, **expected})
        if path != legacy:
            assert next(row for row in answer["rows"] if row["pos"] == 100) == {
                "pos": 100
            }
    result = _lookup_mcp.call(
        "query_variants",
        path=str(variant_tables["sqlite"]),
        rsid="rs4",
        columns=list(expected),
    )
    assert result["structuredContent"]["rows"] == [expected]


def test_2645_queries_refuse_online_only_files_without_reading(
    work: Path,
    variant_tables: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno

    from wgsextract_cli.core import paths as core_paths

    manifest = work / "sample.manifest.json"
    manifest.write_text(
        json.dumps({"schema": "wgsextract.result/1", "status": "ok"}),
        encoding="utf-8",
    )
    report = work / "HG002_personal_report.json"
    report.write_text(
        json.dumps({"schema": "wgsextract.personal-report/1", "sections": {}}),
        encoding="utf-8",
    )
    targets = [
        ("read_manifest", manifest),
        ("report_section", report),
        *[("query_variants", table) for table in variant_tables.values()],
    ]
    offline_inodes = {target.stat().st_ino for _, target in targets}
    monkeypatch.setattr(core_paths, "sys", type("S", (), {"platform": "darwin"})())
    monkeypatch.setattr(
        core_paths,
        "is_cloud_offline",
        lambda info: info.st_ino in offline_inodes,
    )
    guard = PathGuard([work])
    for name, target in targets:
        with pytest.raises(RequestError) as refused:
            queries.QUERIES[name].run(guard, {"path": str(target)})
        assert (refused.value.status, refused.value.code) == (
            409,
            "file_online_only",
        ), (name, target)

    if sys.platform != "win32":
        # Simulate macOS eviction racing stat: os.open returns EDEADLK under
        # IOPOL_MATERIALIZE_DATALESS_FILES_OFF and must map to 409 file_online_only.
        monkeypatch.setattr(core_paths, "is_cloud_offline", lambda info: False)
        real_open = os.open

        def deadlk_open(path_arg: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if (
                isinstance(path_arg, (str, bytes, os.PathLike))
                and os.fsdecode(path_arg) == manifest.name
            ):
                raise OSError(errno.EDEADLK, "dataless read refused")
            return real_open(path_arg, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", deadlk_open)
        monkeypatch.setattr(os, "supports_dir_fd", {*os.supports_dir_fd, deadlk_open})
        with pytest.raises(RequestError) as refused:
            queries.QUERIES["read_manifest"].run(guard, {"path": str(manifest)})
        assert (refused.value.status, refused.value.code) == (
            409,
            "file_online_only",
        )


def test_2645_sqlite_variants_query_uses_immutable_uri_and_ignores_wal_sidecars(
    tmp_path: Path,
    work: Path,
    client: Client,
    variant_tables: dict[str, Path],
) -> None:
    db_path = work / "wal_variants.sqlite"
    shutil.copy2(variant_tables["sqlite"], db_path)
    # Switch the SQLite header to WAL mode (bytes 18-19 == 2), then clean up
    # any sidecars and place an out-of-scope symlink at <db>-wal.
    with contextlib.closing(sqlite3.connect(db_path)) as con, con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    wal = Path(f"{db_path}-wal")
    shm = Path(f"{db_path}-shm")
    wal.unlink(missing_ok=True)
    shm.unlink(missing_ok=True)

    outside = tmp_path / "outside_wal"
    outside.write_bytes(b"corrupt-out-of-scope-wal-payload")
    if sys.platform != "win32":
        wal.symlink_to(outside)

    query = urllib.parse.urlencode({"path": str(db_path), "rsid": "rs4"})
    status, body = client.request("GET", f"/variants?{query}")
    assert status == 200, body
    assert [row["pos"] for row in body["rows"]] == [400]
    # immutable=1 must never create -shm on disk during a read-only lookup.
    assert not shm.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks and FIFOs")
def test_2645_report_dir_refuses_older_outside_symlink_and_queries_refuse_fifos(
    tmp_path: Path, work: Path, client: Client
) -> None:
    sample = work / "HG002"
    sample.mkdir()
    valid_report = sample / "HG002_personal_report.json"
    valid_report.write_text(
        json.dumps(
            {
                "schema": "wgsextract.personal-report/1",
                "sample": {"name": "HG002"},
                "disclaimer": "demo",
                "sections": {"pgx": {"status": "ok", "summary": "ok"}},
            }
        ),
        encoding="utf-8",
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    older_outside = outside / "OLD_personal_report.json"
    older_outside.write_text("{}", encoding="utf-8")
    # Make the outside file strictly older than HG002 so a stat()-then-sort
    # implementation would probe it and still pick HG002 without refusing.
    old_mtime = valid_report.stat().st_mtime - 3600
    os.utime(older_outside, (old_mtime, old_mtime))
    (sample / older_outside.name).symlink_to(older_outside)

    fifo = work / "trap_variants.tsv"
    os.mkfifo(fifo)

    status, body = client.request(
        "GET", "/report?" + urllib.parse.urlencode({"path": str(sample)})
    )
    assert (status, body["error"]["code"]) == (403, "path_not_allowed"), body

    status, body = client.request(
        "GET", "/variants?" + urllib.parse.urlencode({"path": str(fifo)})
    )
    assert status in (403, 404), body


def test_2645_sqlite_queries_pinned_descriptor_and_enforces_size_limit(
    work: Path,
    variant_tables: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = work / "pinned_variants.sqlite"
    shutil.copy(variant_tables["sqlite"], db_path)
    replacement = work / "replacement_variants.sqlite"
    shutil.copy(variant_tables["sqlite"], replacement)
    with contextlib.closing(sqlite3.connect(replacement)) as con, con:
        con.execute("UPDATE variants SET gene = 'SWAPPED_GENE' WHERE rsid = 'rs4'")

    # Record every sqlite3.connect target and swap db_path on disk right after
    # open_lookup_dir checks the WAL so a pathname connect would read SWAPPED_GENE.
    seen_targets: list[object] = []
    real_connect = sqlite3.connect
    real_open_dir = queries.open_lookup_dir
    swapped = False
    open_calls = 0

    def spy_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        seen_targets.append(database)
        return real_connect(database, *args, **kwargs)

    @contextlib.contextmanager
    def swap_after_dir_check(value: Path) -> Any:
        nonlocal swapped, open_calls
        open_calls += 1
        with real_open_dir(value) as directory:
            yield directory
        if (
            open_calls >= 2
            and not swapped
            and Path(value).resolve() == db_path.parent.resolve()
        ):
            swapped = True
            if sys.platform == "win32":
                # Native Windows opens exclude delete/write sharing, so
                # replacing the open file fails while the handle is pinned.
                with pytest.raises(PermissionError):
                    os.replace(replacement, db_path)
            else:
                os.replace(replacement, db_path)

    monkeypatch.setattr(sqlite3, "connect", spy_connect)
    monkeypatch.setattr(queries, "open_lookup_dir", swap_after_dir_check)
    guard = PathGuard([work])
    body = queries.QUERIES["query_variants"].run(
        guard, {"path": str(db_path), "rsid": "rs4"}
    )
    assert [row["gene"] for row in body["rows"]] == ["GENEB"]
    assert swapped
    assert seen_targets == [":memory:"]

    # Oversized SQLite databases are refused cleanly before buffering into RAM.
    monkeypatch.setattr(queries, "MAX_SQLITE_BYTES", 1024)
    with pytest.raises(RequestError) as refused:
        queries.QUERIES["query_variants"].run(
            guard, {"path": str(db_path), "rsid": "rs4"}
        )
    assert (refused.value.status, refused.value.code) == (413, "too_large")


def test_2645_sqlite_refuses_uncheckpointed_live_wal(
    work: Path,
    client: Client,
    variant_tables: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = work / "live_wal_variants.sqlite"
    shutil.copy2(variant_tables["sqlite"], db_path)
    guard = PathGuard([work])
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO variants (chrom, pos, rsid, gene, confidence) "
            "VALUES ('chr1', 999, 'rs999', 'WAL_ONLY_GENE', 'high')"
        )
        writer.commit()
        wal = Path(f"{db_path}-wal")
        assert wal.is_file() and wal.stat().st_size > 0

        query = urllib.parse.urlencode({"path": str(db_path)})
        status, body = client.request("GET", f"/variants?{query}")
        assert (status, body["error"]["code"]) == (
            409,
            "sqlite_wal_active",
        ), body

        # Simulate Windows ERROR_SHARING_VIOLATION (409 file_changed) on open:
        # a live -wal still reports sqlite_wal_active, while a busy DB without a
        # non-empty -wal preserves file_changed.
        @contextlib.contextmanager
        def busy_open(*_args: Any, **_kwargs: Any) -> Any:
            raise queries.RequestError(
                409,
                "file_changed",
                "Lookup file is busy; close writers and retry.",
            )
            yield  # pragma: no cover

        with monkeypatch.context() as patched:
            patched.setattr(queries, "open_lookup_file", busy_open)
            with pytest.raises(RequestError) as refused:
                queries.QUERIES["query_variants"].run(guard, {"path": str(db_path)})
            assert (refused.value.status, refused.value.code) == (
                409,
                "sqlite_wal_active",
            )

        # Once checkpointed and truncated, the query succeeds and sees the new row.
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        writer.close()

    with monkeypatch.context() as patched:
        patched.setattr(queries, "open_lookup_file", busy_open)
        with pytest.raises(RequestError) as refused:
            queries.QUERIES["query_variants"].run(guard, {"path": str(db_path)})
        assert (refused.value.status, refused.value.code) == (409, "file_changed")

    query = urllib.parse.urlencode({"path": str(db_path), "rsid": "rs999"})
    status, body = client.request("GET", f"/variants?{query}")
    assert status == 200, body
    assert [row["gene"] for row in body["rows"]] == ["WAL_ONLY_GENE"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX dir_fd scandir")
def test_2645_report_dir_enumerates_pinned_fd(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = work / "HG002"
    sample.mkdir()
    older = sample / "A_personal_report.json"
    newer = sample / "B_personal_report.json"
    for target, label in ((older, "older"), (newer, "newer")):
        target.write_text(
            json.dumps(
                {
                    "schema": "wgsextract.report/1",
                    "sample": {"name": label},
                    "disclaimer": "demo",
                    "sections": {"pgx": {"status": "ok", "summary": label}},
                }
            ),
            encoding="utf-8",
        )
    old_time = newer.stat().st_mtime - 600
    os.utime(older, (old_time, old_time))

    scandir_args: list[object] = []
    real_scandir = os.scandir

    def spy_scandir(target: Any = ".") -> Any:
        scandir_args.append(target)
        return real_scandir(target)

    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {spy_scandir})
    body = queries.QUERIES["report_section"].run(
        PathGuard([work]), {"path": str(sample)}
    )
    assert body["sample"] == {"name": "newer"}
    assert scandir_args and all(isinstance(arg, int) for arg in scandir_args)
