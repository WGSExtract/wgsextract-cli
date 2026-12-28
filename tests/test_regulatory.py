"""#1624: SCREEN cCRE annotations are explicit, offline and allele-specific."""

import csv
import errno
import gzip
import hashlib
import json
import os
import re
import shutil
import signal
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from uuid import uuid4

import pytest

from tests.cli_helpers import run_cli
from tests.fakes.in_process_cli import run_cli_in_process
from tests.home_isolation import state_directory_setting
from tests.http_server import serving
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.api.annotate import AnnotateRegulatoryParams
from wgsextract_cli.api.data import DataCheckParams, DataGetParams
from wgsextract_cli.commands.annotate import regulatory
from wgsextract_cli.core import regulatory_data, regulatory_overlap
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock, exclusive_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.utils import popen, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

BED = (
    b"chr1\t9\t11\tEH38D2\tEH38E2\tPLS\n"
    b"chr1\t9\t11\tEH38D2\tEH38E2\tPLS\n"
    b"chr1\t10\t11\tEH38D1\tEH38E1\tCA-TF\n"
    b"chr1\t13\t14\tEH38D3\tEH38E3\tdELS\n"
)


def _vcf(directory: Path, header: str = "##contig=<ID=1,length=248956422>\n") -> Path:
    path = directory / "sample.vcf"
    path.write_text(
        "##fileformat=VCFv4.2\n"
        + header
        + '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "1\t9\t.\tA\tG\t.\tPASS\t.\tGT\t1/1\n"
        "1\t10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
        "1\t11\t.\tAC\tAT,TC,*\t.\tPASS\t.\tGT\t1|2\n"
        "1\t11\t.\tA\tAT\t.\tPASS\t.\tGT\t0/1\n"
        "1\t12\t.\tACG\tA\t.\tPASS\t.\tGT\t0/1\n"
        "1\t13\t.\tA\tAT\t.\tPASS\t.\tGT\t0/1\n"
        "1\t14\t.\tA\t<NON_REF>\t.\tPASS\tEND=20\tGT\t0/0\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture(autouse=True)
def _fast_regulatory_probes(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    install_session_probe_cache(monkeypatch, tmp_path_factory)


def _cached_imported_library(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    tool_stamps: list[str] = []
    for name in ("bgzip", "tabix"):
        configured = get_tool_path(name)
        if not configured or not cacheable_tool(configured):
            return None
        try:
            resolved = Path(configured).resolve()
        except OSError:
            return None
        tool_stamps.append(f"{name}={resolved}:{file_stamp(resolved)}")
    key_material = "\n".join(
        [
            hashlib.sha256(BED).hexdigest(),
            *tool_stamps,
        ]
    ).encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()[:16]
    cache_root = shared_basetemp_cache(tmp_path_factory, "regulatory-imported")
    entry = cache_root / digest
    ready = entry / ".ready"
    library = entry / "library"
    if ready.is_file() and library.is_dir():
        return library
    cache_root.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if ready.is_file() and library.is_dir():
            return library
        if entry.exists():
            shutil.rmtree(entry)
        entry.mkdir(parents=True)
        try:
            bed = entry / "screen.bed.gz"
            bed.write_bytes(gzip.compress(BED))
            result = api.data.get(
                DataGetParams(dataset="regulatory", ref=library, bed=bed, network="off")
            )
            assert result.details
            track = result.details["regulatory_source"]
            assert isinstance(track, dict) and track["origin"] == "local-import"
            ready.touch()
        except BaseException:
            shutil.rmtree(entry, ignore_errors=True)
            raise
    return library


@pytest.fixture
def imported(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    library = tmp_path / "library"
    cached = _cached_imported_library(tmp_path_factory)
    if cached is not None:
        shutil.copytree(cached, library, copy_function=shutil.copy2)
        track = regulatory_data.provenance(
            regulatory_data.path(str(library)), verify=True
        )
        assert isinstance(track, dict) and track["origin"] == "local-import"
        return library
    bed = tmp_path / "screen.bed.gz"
    bed.write_bytes(gzip.compress(BED))
    result = api.data.get(
        DataGetParams(dataset="regulatory", ref=library, bed=bed, network="off")
    )
    assert result.details
    track = result.details["regulatory_source"]
    assert isinstance(track, dict) and track["origin"] == "local-import"
    return library


def test_1722_screen_bgzip_honours_cli_override_and_config(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path) + "cpu_threads = 2\n", encoding="utf-8"
    )
    bed = tmp_path / "screen.bed"
    bed.write_bytes(BED)
    tables = []
    for expected, flags in [(2, []), (1, ["--threads", "1"])]:
        library = tmp_path / f"library-{expected}"
        rc, stdout, err = run_cli_in_process(
            [
                "--config",
                str(config),
                "--json",
                *flags,
                "data",
                "get",
                "regulatory",
                "--ref",
                str(library),
                "--bed",
                str(bed),
            ]
        )
        assert rc == 0, err
        assert (
            json.loads(stdout)["provenance"]["params"]["thread_plan"]["compression"]
            == expected
        )
        tables.append(regulatory_data.path(str(library)))

    assert tables[0].read_bytes() == tables[1].read_bytes()
    row = run_command(["tabix", tables[0], "chr1:14-14"], capture_output=True)
    assert row.stdout.strip() == "chr1\t13\t14\tEH38E3\tdELS"


@pytest.mark.parametrize("tool", ["bcftools", "bgzip", "tabix"])
def test_1887_stopped_screen_tool_is_reported_as_cancellation(
    tmp_path: Path, imported: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    if os.name == "nt":
        stopped = "import ctypes; ctypes.windll.kernel32.ExitProcess(0xC000013A)"
        expected = 128 + signal.SIGINT
    else:
        stopped = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
        expected = 128 + signal.SIGTERM

    def launch(args, **kwargs):
        if args[0] != tool:
            return popen(args, **kwargs)
        prefix = (
            "print('chr1\\t10', end='', flush=True); "
            if tool in {"bcftools", "tabix"}
            else ""
        )
        command = [sys.executable, "-c", prefix + stopped]
        process = popen(command, **kwargs)
        if tool == "bgzip" and os.name != "nt":
            # Simulate the CRT error from Windows shard 3 on Linux too.
            stdin = process.stdin
            assert stdin is not None

            def close():
                if stdin.closed:
                    return
                with suppress(BrokenPipeError):
                    stdin.close()
                raise OSError(errno.EINVAL, "closed compressor pipe")

            process.stdin = Mock(wraps=stdin, close=close)
        return process

    monkeypatch.setattr(regulatory, "popen", launch)
    monkeypatch.setattr(regulatory_overlap, "popen", launch)
    out = tmp_path / "stopped"
    result = api.annotate.regulatory(
        AnnotateRegulatoryParams(input=_vcf(tmp_path), ref=imported, outdir=out),
        check=False,
    )
    assert result.status == "cancelled"
    assert result.exit_code == expected
    assert not (out / "regulatory_annotated.vcf.gz").exists()


@pytest.mark.parametrize("requested", [False, True], ids=["failure", "cancelled"])
def test_1887_bgzip_exit_one_preserves_the_stop_request(
    tmp_path: Path, imported: Path, monkeypatch: pytest.MonkeyPatch, requested: bool
) -> None:
    cancel = api.CancelToken()

    def launch(args, **kwargs):
        if args[0] != "bgzip":
            return popen(args, **kwargs)
        process = popen([sys.executable, "-c", "raise SystemExit(1)"], **kwargs)
        stdin = process.stdin
        assert stdin is not None

        def close():
            if stdin.closed:
                return
            process.wait(timeout=10)
            if requested:
                cancel.cancel()
            with suppress(OSError):
                stdin.close()
            raise OSError(errno.EINVAL, "closed compressor pipe")

        process.stdin = Mock(wraps=stdin, close=close)
        return process

    monkeypatch.setattr(regulatory, "popen", launch)
    out = tmp_path / "exit-one"
    result = api.annotate.regulatory(
        AnnotateRegulatoryParams(input=_vcf(tmp_path), ref=imported, outdir=out),
        cancel=cancel,
        check=False,
    )
    assert (result.status, result.exit_code) == (
        ("cancelled", 130) if requested else ("failed", 1)
    )
    assert not (out / "regulatory_annotated.vcf.gz").exists()


@pytest.mark.parametrize("chain", [False, True], ids=["standalone", "chain"])
def test_1624_screen_tracks_only_changed_allele_bases(
    tmp_path: Path, imported: Path, chain: bool
) -> None:
    vcf = _vcf(tmp_path)
    out = tmp_path / "annotation"
    command = (
        ["chain", "--annotations", "regulatory", "--to-table"]
        if chain
        else ["regulatory"]
    )
    rc, _, err = run_cli_in_process(
        [
            "--network",
            "off",
            "annotate",
            *command,
            "--input",
            str(vcf),
            "--ref",
            str(imported),
            "--outdir",
            str(out),
        ]
    )
    assert rc == 0, err
    annotated = out / (
        "chain_annotated.vcf.gz" if chain else "regulatory_annotated.vcf.gz"
    )
    got = run_command(
        ["bcftools", "query", "-f", r"%POS\t%CCRE_CLASS\t%CCRE_ID[\t%GT]\n", annotated],
        capture_output=True,
    )
    assert got.stdout.splitlines() == [
        "9\t.\t.\t1/1",
        "10\tPLS\tEH38E2\t0/1",
        "11\t.,CA-TF|PLS,.\t.,EH38E1|EH38E2,.\t1|2",
        "11\t.\t.\t0/1",
        "12\tdELS\tEH38E3\t0/1",
        "13\tdELS\tEH38E3\t0/1",
        "14\t.\t.\t0/0",
    ]
    assert run_command(["tabix", annotated, "1:13-13"], capture_output=True).stdout
    if not chain:
        result = api.vcf.export(api.vcf.VcfExportParams(input=annotated, outdir=out))
        tables = [
            Path(item.path)
            for item in result.outputs
            if str(item.path).endswith(".tsv")
        ]
        (table,) = tables
    else:
        (table,) = out.glob("*.tsv")
    with table.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    at_11 = {(row["alt"], row["ccre_class"]) for row in rows if row["pos"] == "11"}
    assert ("AT", "") in at_11
    assert ("TC", "CA-TF|PLS") in at_11


def test_2002_screen_install_reuses_a_partial_from_the_same_source(
    tmp_path, monkeypatch
):
    table = regulatory_data.path(str(tmp_path))
    with serving(BED) as source:
        source.etags = True
        monkeypatch.setattr(regulatory_data, "URL", source.url)
        monkeypatch.setattr(regulatory_data, "SHA256", hashlib.sha256(BED).hexdigest())
        kept = BED[:40]
        source.leave_partial(source.url, table, kept)
        result = api.data.get(DataGetParams(dataset="regulatory", ref=tmp_path))
        assert result.status == "ok" and table.is_file()
        assert f"bytes={len(kept)}-" in source.gets()


class _GuardedTemporaryDirectory(TemporaryDirectory):
    """Fails clean-up while a lock guard inside is held, as Windows does."""

    def cleanup(self) -> None:
        try:
            for guard in Path(self.name).glob("*.guard"):
                with exclusive_lock(guard.with_suffix(""), timeout=0):
                    pass
        finally:
            super().cleanup()


def test_2424_screen_install_releases_download_locks_before_removing_its_stage(
    tmp_path, monkeypatch
):
    table = regulatory_data.path(str(tmp_path))
    monkeypatch.setattr(
        regulatory_data, "TemporaryDirectory", _GuardedTemporaryDirectory
    )
    with serving(BED) as source:
        monkeypatch.setattr(regulatory_data, "URL", source.url)
        monkeypatch.setattr(regulatory_data, "SHA256", hashlib.sha256(BED).hexdigest())
        # The API call holds output locks until it returns; the download into
        # the temporary stage must not.
        result = api.data.get(DataGetParams(dataset="regulatory", ref=tmp_path))
    assert result.status == "ok" and table.is_file()


def test_1624_missing_screen_requires_download_and_is_reused_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vcf = _vcf(tmp_path)
    library = tmp_path / "library"
    path = f"{uuid4().hex}/release.bed"
    with serving(data=None) as server:
        server.files[path] = BED
        monkeypatch.setattr(regulatory_data, "URL", server.url_for(path))
        monkeypatch.setattr(regulatory_data, "SHA256", hashlib.sha256(BED).hexdigest())
        with pytest.raises(api.CommandFailed, match=r"SCREEN.*data get regulatory"):
            api.data.check(DataCheckParams(dataset="regulatory", ref=library))
        params = AnnotateRegulatoryParams(
            input=vcf, ref=library, outdir=tmp_path / "annotation"
        )
        with pytest.raises(api.CommandFailed, match=r"SCREEN.*data get regulatory"):
            api.annotate.regulatory(params)
        rc, stdout, err = run_cli_in_process(
            [
                "--json",
                "tools",
                "needs",
                "--",
                "annotate",
                "regulatory",
                "--input",
                str(vcf),
                "--ref",
                str(library),
            ]
        )
        assert rc == 0, err
        (item,) = json.loads(stdout)["details"]["missing"]
        assert item["id"] == "regulatory"
        assert item["installArguments"][:3] == ["data", "get", "regulatory"]
        assert not server.requests
        installed = api.data.get(DataGetParams(dataset="regulatory", ref=library))
        assert path in server.get_paths
        assert installed.details
        track = installed.details["regulatory_source"]
        assert isinstance(track, dict) and track["source_url"] == server.url_for(path)

        server.requests.clear()
        api.data.check(
            DataCheckParams(dataset="regulatory", ref=library, network="off")
        )
        api.annotate.regulatory(params)
        assert not server.requests


def test_1624_bad_checksum_never_publishes_or_replaces_screen(
    tmp_path: Path, imported: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = f"{uuid4().hex}/bad.bed"
    with serving(data=None) as server:
        server.files[path] = BED + b"bad"
        monkeypatch.setattr(regulatory_data, "URL", server.url_for(path))
        monkeypatch.setattr(regulatory_data, "SHA256", hashlib.sha256(BED).hexdigest())
        with pytest.raises(api.CommandFailed, match="SHA-256"):
            api.data.get(DataGetParams(dataset="regulatory", ref=imported))
    vcf = _vcf(tmp_path)
    result = api.annotate.regulatory(AnnotateRegulatoryParams(input=vcf, ref=imported))
    assert result.details
    track = result.details["regulatory_source"]
    assert isinstance(track, dict) and track["origin"] == "local-import"
    index = imported / "downloads" / "screen-v4-hg38.bed.gz.tbi"
    index.write_bytes(b"damaged")
    with pytest.raises(api.CommandFailed, match=r"SCREEN.*data get regulatory"):
        api.annotate.regulatory(
            AnnotateRegulatoryParams(
                input=vcf, ref=imported, outdir=tmp_path / "damaged"
            )
        )


@pytest.mark.parametrize(
    ("header", "evidence"),
    [
        ("##contig=<ID=1,length=249250621>\n", "249,250,621"),
        ("##contig=<ID=1>\n", "no build"),
        ("##assembly=GRCh37\n##contig=<ID=1,length=248956422>\n", "hg19"),
        ("##assembly=GRCh37\n##reference=GRCh38.fa\n##contig=<ID=1>\n", "hg19"),
        ("##assembly=GRCh38\n##contig=<length=249250621,ID=1>\n", "249,250,621"),
    ],
)
def test_1624_refuses_other_or_unidentified_builds(
    tmp_path: Path,
    imported: Path,
    header: str,
    evidence: str,
) -> None:
    vcf = _vcf(tmp_path, header)
    with pytest.raises(api.CommandFailed, match=re.escape(evidence)):
        api.annotate.regulatory(AnnotateRegulatoryParams(input=vcf, ref=imported))
    assert not (tmp_path / "regulatory_annotated.vcf.gz").exists()


@pytest.mark.parametrize(
    ("header", "conflict"),
    [
        ("##assembly=38\n##contig=<ID=1>\n", False),
        ('##contig=<ID=1,assembly="38">\n', False),
        ("##reference=GRCh38.fa\n##contig=<ID=1,assembly=37>\n", True),
        ("##contig=<ID=1,assembly=hs38d1project/GRCh37.fa>\n", True),
    ],
)
def test_1682_numeric_assembly_declarations_are_build_evidence(
    tmp_path: Path, imported: Path, header: str, conflict: bool
) -> None:
    params = AnnotateRegulatoryParams(
        input=_vcf(tmp_path, header), ref=imported, outdir=tmp_path
    )
    output = tmp_path / "regulatory_annotated.vcf.gz"
    if conflict:
        with pytest.raises(api.CommandFailed, match="hg19"):
            api.annotate.regulatory(params)
        assert not output.exists()
    else:
        api.annotate.regulatory(params)
        assert output.is_file()


def test_1624_refseq_and_reannotation_preserve_unrelated_utf8(
    tmp_path: Path, imported: Path
) -> None:
    vcf = tmp_path / "accession.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=NC_000001.11,length=248956422>\n"
        '##INFO=<Number=1,Type=Integer,Description="Old, score",ID=CCRE_CLASS>\n'
        '##INFO=<ID=TEXT,Number=1,Type=String,Description="café">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "NC_000001.11\t10\t.\tA\tG\t.\tPASS\tCCRE_CLASS=8;TEXT=café\n",
        encoding="utf-8",
    )
    rc, _, err = run_cli(
        [
            "annotate",
            "regulatory",
            "--input",
            str(vcf),
            "--ref",
            str(imported),
            "--outdir",
            str(tmp_path),
        ],
        env={"LC_ALL": "C", "PYTHONUTF8": "0"},
    )
    assert rc == 0, err
    with gzip.open(
        tmp_path / "regulatory_annotated.vcf.gz", "rt", encoding="utf-8"
    ) as file:
        result = file.read()
    assert result.count("ID=CCRE_CLASS") == 1
    assert "CCRE_CLASS=PLS" in result
    assert "TEXT=café" in result
    assert 'Description="café"' in result


def test_1663_refuses_to_replace_input_through_symlinked_outdir(
    tmp_path: Path, imported: Path
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(source, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    vcf = source / "regulatory_annotated.vcf.gz"
    original = gzip.compress(_vcf(source).read_bytes())
    vcf.write_bytes(original)

    with pytest.raises(api.CommandFailed, match=r"overwrite its input.*--outdir"):
        api.annotate.regulatory(
            AnnotateRegulatoryParams(
                input=vcf, ref=imported, outdir=alias, network="off"
            )
        )
    assert vcf.read_bytes() == original


def test_2606_resolver_discovers_screen_installed_with_patched_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ReferenceLibrary.regulatory_file uses the same live regulatory_data pins."""
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    library = tmp_path / "library"
    with serving(BED) as source:
        monkeypatch.setattr(regulatory_data, "URL", source.url)
        monkeypatch.setattr(regulatory_data, "SHA256", hashlib.sha256(BED).hexdigest())
        api.data.get(DataGetParams(dataset="regulatory", ref=library))
        discovered = ReferenceLibrary(str(library)).regulatory_file
        assert discovered == str(regulatory_data.path(str(library)))


def test_3157_local_import_hashes_compressed_snapshot(tmp_path, monkeypatch):
    source = tmp_path / "input.bed"
    source.write_bytes(BED)
    from contextlib import contextmanager

    original_open = Path.open

    @contextmanager
    def replacing_reader(path, *args, **kwargs):
        with original_open(path, *args, **kwargs) as stream:
            yield stream
        source.write_bytes(BED.replace(b"EH38E2", b"EH38E9"))

    def open_with_replacement(path, *args, **kwargs):
        if args == ("rb",) and (path == source or path.name == "source.bed"):
            return replacing_reader(path, *args, **kwargs)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_with_replacement)
    table = tmp_path / "track.bed.gz"
    regulatory_data.install(table, source)
    receipt = json.loads(regulatory_data.marker(table).read_text())
    assert receipt["source_sha256"] == hashlib.sha256(BED).hexdigest()
    assert b"EH38E2" in gzip.decompress(table.read_bytes())
    assert b"EH38E9" not in gzip.decompress(table.read_bytes())


def test_3157_sparse_query_reports_already_failed_child(tmp_path, monkeypatch):
    import subprocess

    from wgsextract_cli.core.errors import WGSExtractError

    real_popen = subprocess.Popen
    children = []

    def failed_query(*args, **kwargs):
        child = real_popen(
            [
                sys.executable,
                "-c",
                "print('chr1\\t100\\t110\\tid\\tPLS'); raise SystemExit(1)",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        child.wait(timeout=5)
        children.append(child)
        return child

    monkeypatch.setattr(regulatory_overlap, "popen", failed_query)
    with pytest.raises(WGSExtractError, match="Could not read SCREEN"):
        with regulatory_overlap._intervals(tmp_path / "track", "chr1", 0) as rows:
            assert next(rows) == (100, 110, "id", "PLS")
    assert children[0].returncode == 1
