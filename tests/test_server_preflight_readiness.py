"""Local input-readiness diagnostics through the HTTP preflight API."""

import contextlib
import gzip
import hashlib
import json
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest

from tests.htslib_helpers import (
    needs_htslib,
    needs_tools,
    write_fasta,
)
from tests.server_contract_validation import validate
from tests.server_helpers import Client, _serve
from tests.session_probe_cache import install_session_probe_cache
from tests.sex_fixtures import distributed_alignment, low_pass_alignment
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_index as bgzip_index
from tests.vcf_pipeline_helpers import fast_bgzip_index_text
from tests.yleaf_helpers import make_data
from wgsextract_cli.api import vcf
from wgsextract_cli.api.vcf_specs.files import VcfIndexParams
from wgsextract_cli.core import dependencies, read_scope
from wgsextract_cli.core.config import get_config_path, reload_settings, scoped_config
from wgsextract_cli.core.managed_binaries import managed_binary
from wgsextract_cli.core.paths import file_generation
from wgsextract_cli.core.ref_library.assets import (
    reference_dict_path,
    sequence_signature,
)
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.vcf_repair import (
    COPY_BYTES,
    COPY_NAMES_TAKEN,
    FOLDER_NOT_WRITABLE,
    compressed_copy_in_use,
    verified_compressed_copy,
)
from wgsextract_cli.server import library_catalog
from wgsextract_cli.server.library import file_stamp
from wgsextract_cli.server.path_guard import PathGuard
from wgsextract_cli.server.preflight_readiness import (
    SORTED_COPY_TOO_LARGE,
    sorted_copy_size_blocker,
    verified_sorted_copy,
)

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(autouse=True)
def _fast_readiness_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    install_session_probe_cache(monkeypatch, tmp_path_factory)


@pytest.fixture(scope="module")
def _readonly_estimates(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Client, Path]]:
    """Share the native daemon only for estimates with explicit, per-case inputs."""
    root = tmp_path_factory.mktemp("readiness_estimates")
    cases = root / "cases"
    cases.mkdir()
    config = root / "config.toml"
    config.write_text("", encoding="utf-8")
    with contextlib.ExitStack() as stack:
        with scoped_config(config):
            client = stack.enter_context(_serve(root, [cases]))
        yield client, cases


def _bgzip_file(source: Path, dest: Path, *, keep: bool = True) -> None:
    if _pysam is not None:
        with _pysam.BGZFile(str(dest), "wb") as sink:
            sink.write(source.read_bytes())
        if not keep:
            source.unlink()
        return
    if keep:
        with dest.open("wb") as stream:
            run_command(["bgzip", "-c", source], stdout=stream)
    else:
        run_command(["bgzip", source])


_SIMPLE_VCF = (
    "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    "1\t2\t.\tA\tG\t.\tPASS\t.\n"
)


@pytest.mark.parametrize(
    ("op", "tool", "environment", "input_name"),
    [
        ("reads/basecall", "dorado", "jartools", "reads.pod5"),
        ("qc/multiqc", "multiqc", "multiqc", "qc-result.json"),
    ],
)
def test_2009_dependency_preflight_identifies_the_exact_optional_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    tool: str,
    environment: str,
    input_name: str,
) -> None:
    if tool == "dorado" and managed_binary(tool) is None:
        pytest.skip("No managed Dorado release on this host.")
    fixture = tmp_path / input_name
    fixture.touch()
    detected: str | None = None
    original = dependencies.get_tool_path

    def installed(name: str, *, fresh: bool = False) -> str | None:
        return detected if name == tool else original(name, fresh=fresh)

    monkeypatch.setattr(dependencies, "get_tool_path", installed)
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        body = {
            "op": op,
            "params": {"input": str(fixture), "outdir": str(tmp_path)},
        }
        route = "/estimate?check_dependencies=1"
        status, report = client.request("POST", route, body)
        assert status == 200 and not report["ready"], report
        validate(report, "Estimate")
        missing = [
            item for item in report["diagnostics"] if item["code"] == "tool_missing"
        ]
        assert [(item["tool"], item["environment"]) for item in missing] == [
            (tool, environment)
        ]
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        detected = str(tmp_path / tool)
        assert client.request("POST", route, body)[1]["ready"]


@needs_tools("bgzip")
def test_1993_library_explains_empty_fragments_and_large_valid_vcf_headers(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "Sample"
    folder.mkdir()
    (folder / "empty.vcf.gz").touch()
    (folder / "fragment.vcf").write_text(
        "##contig=<ID=1,length=1000>\n1\t2\t.\tA\tG\t.\tPASS\t.\n", encoding="utf-8"
    )
    (folder / "oversized.vcf").write_text(
        "##fileformat=VCFv4.2\n##description=" + ("a" * (16 << 20)) + "\n",
        encoding="utf-8",
    )
    source = folder / "many-contigs.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n"
        + "".join(
            f'##contig=<ID=alt{i:05d},length=12000,assembly="synthetic-with-decoys">\n'
            for i in range(6000)
        )
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSampleA\tSampleB\n"
        "alt00000\t2\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\t1/1\n",
        encoding="utf-8",
    )
    _bgzip_file(source, Path(f"{source}.gz"), keep=False)
    with _serve(tmp_path, [folder]) as client:
        _, library = client.request("GET", "/library?include_unlisted=1")
        files = {
            file["name"]: file["readiness"]
            for person in library["people"]
            for file in person["files"]
        }
        assert "empty (0 bytes)" in files["empty.vcf.gz"]["variant_problem"]
        assert "##fileformat / #CHROM" in files["fragment.vcf"]["variant_problem"]
        for name in ("empty.vcf.gz", "fragment.vcf"):
            assert "repairs" not in files[name]
        for name, expected in (
            ("empty.vcf.gz", "empty (0 bytes)"),
            ("fragment.vcf", "##fileformat / #CHROM"),
            ("oversized.vcf", "16 MiB"),
        ):
            _, bad = client.request(
                "POST",
                "/estimate",
                {"op": "vcf/index", "params": {"input": str(folder / name)}},
            )
            problem = bad["diagnostics"][0]
            assert problem["code"] == "variant_header_unreadable"
            assert problem["path"] == str(folder / name)
            assert expected in problem["message"]
            assert "repair" not in problem
        assert "16 MiB" in files["oversized.vcf"]["variant_problem"]
        assert files["many-contigs.vcf.gz"]["index"] == "missing"
        assert "variant_problem" not in files["many-contigs.vcf.gz"]
        status, estimate = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/index",
                "params": {"input": str(folder / "many-contigs.vcf.gz")},
            },
        )
        assert status == 200 and estimate["ready"]


@needs_htslib
def test_1993_library_quick_copy_publishes_an_index_without_replacing_existing_files(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "Sample"
    folder.mkdir()
    source = folder / "calls.vcf"
    source.write_text(_SIMPLE_VCF, encoding="utf-8")
    zipped = folder / "ordinary.vcf.gz"
    zipped.write_bytes(gzip.compress(_SIMPLE_VCF.encode()))
    existing = folder / "existing.vcf"
    existing.write_text(_SIMPLE_VCF, encoding="utf-8")
    existing_copy = folder / "existing.vcf.gz"
    with existing_copy.open("wb") as stream:
        run_command(["bgzip", "-c", existing], stdout=stream)
    run_command(["tabix", "-p", "vcf", existing_copy])
    conflict = folder / "different.vcf"
    conflict.write_text(_SIMPLE_VCF.replace("A\tG", "A\tT"), encoding="utf-8")
    occupied = folder / "different.vcf.gz"
    occupied.write_bytes(existing_copy.read_bytes())

    def index_problem(client: Any, source: Path) -> dict[str, Any]:
        status, report = client.request(
            "POST", "/estimate", {"op": "vcf/index", "params": {"input": str(source)}}
        )
        assert status == 200 and not report["ready"]
        return report["diagnostics"][0]

    with _serve(tmp_path, [folder]) as client:
        status, library = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        files = {file["name"]: file for p in library["people"] for file in p["files"]}
        assert files["calls.vcf"]["readiness"]["quick_compress"]
        assert files["calls.vcf"]["readiness"]["repairs"] == [
            {
                "op": "vcf/compress",
                "path": str(source),
                "params": {"input": str(source), "new_copy": True},
            }
        ]
        assert files["ordinary.vcf.gz"]["readiness"]["repairs"] == [
            {
                "op": "vcf/compress",
                "path": str(zipped),
                "params": {"input": str(zipped), "new_copy": True},
            }
        ]
        assert (
            files["existing.vcf"]["compressed_copy_id"]
            == files["existing.vcf.gz"]["id"]
        )
        # #2888: a pre-existing, indexed, byte-identical BGZF copy covers the
        # original in both paths, so neither offers another fix.
        assert "repairs" not in files["existing.vcf"].get("readiness", {})
        problem = index_problem(client, existing)
        assert problem["message"] == compressed_copy_in_use(existing_copy)
        assert "repair" not in problem
        assert "already exists" in files["different.vcf"]["readiness"]["index_blocker"]
        problem = index_problem(client, conflict)
        assert problem["repair"]["op"] == "vcf/sort"

        params = {"input": str(source), "new_copy": True}
        status, estimate = client.request(
            "POST", "/estimate", {"op": "vcf/compress", "params": params}
        )
        assert status == 200 and estimate["ready"]
        status, result = client.request("POST", "/ops/vcf/compress?wait=25", params)
        assert status == 200 and result["status"] == "succeeded", result
        indexed = folder / "calls.vcf.gz"
        assert (
            run_command(
                ["bcftools", "index", "-n", indexed], capture_output=True
            ).stdout.strip()
            == "1"
        )
        assert source.read_text(encoding="utf-8") == _SIMPLE_VCF
        _, library = client.request("GET", "/library?include_unlisted=1")
        files = {file["name"]: file for p in library["people"] for file in p["files"]}
        assert files["calls.vcf"]["compressed_copy_id"] == files["calls.vcf.gz"]["id"]
        assert "repairs" not in files["calls.vcf"].get("readiness", {})
        problem = index_problem(client, source)
        assert problem["message"] == compressed_copy_in_use(indexed)
        assert "repair" not in problem
        before = occupied.read_bytes()
        status, result = client.request(
            "POST",
            "/ops/vcf/compress?wait=25",
            {"input": str(conflict), "new_copy": True},
        )
        assert status >= 400 or result["status"] == "failed"
        assert occupied.read_bytes() == before


@needs_tools("bgzip")
def test_2888_verified_compressed_copy_needs_identical_bgzf_bytes_it_may_read(
    tmp_path: Path,
) -> None:
    source = tmp_path / "calls.vcf"
    source.write_text(_SIMPLE_VCF, encoding="utf-8")
    copy = tmp_path / "calls.vcf.gz"
    with copy.open("wb") as stream:
        run_command(["bgzip", "-c", source], stdout=stream)
    bgzf = copy.read_bytes()
    assert verified_compressed_copy(source, lambda _path: True) == copy
    # The copy is outside the folders this request may read.
    assert verified_compressed_copy(source, lambda item: item != copy) is None

    # Same text, but ordinary gzip: htslib can't index it.
    copy.write_bytes(gzip.compress(_SIMPLE_VCF.encode()))
    assert verified_compressed_copy(source, lambda _path: True) is None
    # A different BGZF VCF, and the same BGZF followed by more data.
    other = tmp_path / "other.vcf"
    other.write_text(_SIMPLE_VCF.replace("A\tG", "A\tT"), encoding="utf-8")
    with copy.open("wb") as stream:
        run_command(["bgzip", "-c", other], stdout=stream)
    assert verified_compressed_copy(source, lambda _path: True) is None
    copy.write_bytes(bgzf[:-28] + gzip.compress(b"1\t3\t.\tA\tC\t.\tPASS\t.\n"))
    assert verified_compressed_copy(source, lambda _path: True) is None
    # Same bytes without the BGZF end marker.
    copy.write_bytes(bgzf[:-28])
    assert verified_compressed_copy(source, lambda _path: True) is None

    # Over the 16 MiB limit the native Library uses, even an identical copy
    # isn't read.
    source.write_bytes(_SIMPLE_VCF.encode().ljust(COPY_BYTES + 1, b"#"))
    with copy.open("wb") as stream:
        run_command(["bgzip", "-c", source], stdout=stream)
    assert verified_compressed_copy(source, lambda _path: True) is None

    if sys.platform != "win32":
        # A link to an identical copy elsewhere isn't a copy beside the file.
        source.write_text(_SIMPLE_VCF, encoding="utf-8")
        elsewhere = tmp_path / "elsewhere.vcf.gz"
        elsewhere.write_bytes(bgzf)
        copy.unlink()
        copy.symlink_to(elsewhere)
        assert verified_compressed_copy(source, lambda _path: True) is None


def test_2896_sorted_copy_needs_current_files_in_read_scope(tmp_path: Path) -> None:
    folder = tmp_path.resolve()
    source = folder / "calls.vcf"
    copy = folder / "calls_sorted.vcf.gz"
    index = folder / "calls_sorted.vcf.gz.csi"
    source.write_text(_SIMPLE_VCF, encoding="utf-8")
    copy.write_bytes(b"sorted")
    index.write_bytes(b"index")
    stamps = {str(p): list(file_stamp(p.lstat())) for p in (source, copy, index)}
    guard = PathGuard([folder])
    assert verified_sorted_copy(source, guard, stamps) == copy
    assert verified_sorted_copy(source, PathGuard([], files=[source]), stamps) is None
    with read_scope.limited_to_folders([], files=[source, copy]):
        assert verified_sorted_copy(source, guard, stamps) is None
    with read_scope.limited_to_folders([], files=[source, index]):
        assert verified_sorted_copy(source, guard, stamps) is None

    index.unlink()
    index.mkdir()
    stamps[str(index)] = list(file_stamp(index.lstat()))
    assert verified_sorted_copy(source, guard, stamps) is None
    index.rmdir()
    index.write_bytes(b"index")
    stamps[str(index)] = list(file_stamp(index.lstat()))
    copy.write_bytes(b"replacement")
    assert verified_sorted_copy(source, guard, stamps) is None


_MAIN_IDENTITY = (
    Path(__file__).resolve().parents[1] / "daemon/internal/library/testdata"
)


def test_2992_main_verdict_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    from wgsextract_cli.server.library_variant_facts import _key

    records = json.loads((_MAIN_IDENTITY / "main-variant-verdicts.json").read_bytes())
    expected = {}
    for name, stamp in (
        ("main.vcf", (1, 2, 7, 100, 200)),
        ("ntfs.vcf", (14007595053694415887, 9223372036854775809, 7, 100, 200)),
    ):
        for resolved in (f"/fixture/{name}", rf"C:\fixture\{name}"):
            # Use main's resolved native path bytes even on a different OS.
            with monkeypatch.context() as patch:
                patch.setattr(Path, "resolve", lambda self, path=resolved: path)
                expected[_key(Path(name), stamp)] = [
                    "variant_truncated",
                    "Saved diagnosis from main",
                ]
    assert records == expected


def test_2992_main_sorted_copy_stamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = json.loads((_MAIN_IDENTITY / "main-sorted-copy.json").read_bytes())
    folder = tmp_path.resolve()
    source = folder / "calls.vcf"
    copy = folder / "calls_sorted.vcf.gz"
    files = (source, copy, folder / "calls_sorted.vcf.gz.csi")
    for path in files:
        path.write_bytes(b"fixture")
    lstat = Path.lstat

    def ntfs_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        info = lstat(path, *args, **kwargs)
        if path not in files:
            return info
        fields = {
            name: getattr(info, name) for name in dir(info) if name.startswith("st_")
        }
        fields.update(
            st_dev=14007595053694415887,
            st_ino=9223372036854775809 + files.index(path),
            st_mtime_ns=100,
            st_ctime_ns=300,
            st_birthtime_ns=300,
        )
        return SimpleNamespace(**fields)

    monkeypatch.setattr(Path, "lstat", ntfs_stat)
    stamps = {str(folder / name): stamp for name, stamp in saved.items()}
    guard = PathGuard([folder])
    assert verified_sorted_copy(source, guard, stamps) == copy
    stamps[str(files[2])][1] += 1
    assert verified_sorted_copy(source, guard, stamps) is None


@pytest.mark.parametrize(
    ("live_inode", "saved_inode", "matches"),
    [
        (20614310289346718769086466, 20614310289346718769086466, True),
        (20614310289346718769086466, 20614310289346718769086466 + (1 << 64), False),
        (
            20614310289346718769086466,
            20614310289346718769086466 & ((1 << 64) - 1),
            False,
        ),
        (9223372036854775809, -9223372036854775807, True),
        (7, 7.0, False),
        (1, True, False),
        (7, "7", False),
        (7, 7 - (1 << 65), False),
    ],
)
def test_2992_sorted_copy_compares_full_unsigned_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_inode: int,
    saved_inode: object,
    matches: bool,
) -> None:
    folder = tmp_path.resolve()
    source = folder / "calls.vcf"
    copy = folder / "calls_sorted.vcf.gz"
    index = folder / "calls_sorted.vcf.gz.csi"
    files = (source, copy, index)
    for path in files:
        path.write_bytes(b"fixture")
    lstat = Path.lstat

    def stat_with_inode(path: Path, *args: Any, **kwargs: Any) -> Any:
        info = lstat(path, *args, **kwargs)
        if path not in files:
            return info
        fields = {
            name: getattr(info, name) for name in dir(info) if name.startswith("st_")
        }
        fields["st_ino"] = live_inode
        return SimpleNamespace(**fields)

    # The kernel metadata seam supplies an exact ReFS or NTFS identifier.
    monkeypatch.setattr(Path, "lstat", stat_with_inode)
    stamps: dict[str, list[object]] = {
        str(path): list(file_stamp(path.lstat())) for path in files
    }
    stamps[str(source)][1] = saved_inode
    found = verified_sorted_copy(source, PathGuard([folder]), stamps)
    assert found == (copy if matches else None)


@needs_htslib
@pytest.mark.parametrize(
    ("unsorted", "large_file"),
    [
        pytest.param(True, "source", id="True-source"),
        pytest.param(False, "copy", id="False-copy"),
    ],
)
def test_2896_large_sorted_copy_guidance_in_library_and_estimate(
    tmp_path: Path, large_file: str, unsorted: bool
) -> None:
    folder = tmp_path / "Alice"
    folder.mkdir()
    source = folder / "calls.vcf"
    copy = folder / "calls_sorted.vcf.gz"
    row = "1\t2\t.\tA\tG\t.\tPASS\t.\n"
    text = _SIMPLE_VCF
    if large_file == "source":
        text += row * ((3 << 20) // len(row) + 1)
    if unsorted:
        text += "1\t1\t.\tA\tG\t.\tPASS\t.\n"
    source.write_text(text, encoding="utf-8")
    fast_bgzip_index_text(copy, _SIMPLE_VCF)
    if large_file == "copy":
        packed = copy.read_bytes()
        copy.write_bytes(packed * ((3 << 20) // len(packed) + 1))
    # Exercise both the sorted-name conflict and the both-names-taken conflict.
    if not unsorted:
        source.with_suffix(".vcf.gz.tbi").write_bytes(b"occupied")
    with _serve(tmp_path, [folder]) as client:
        status, inventory = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        native = next(
            file
            for person in inventory["people"]
            for file in person["files"]
            if file["name"] == source.name
        )
        assert native["readiness"]["index_blocker"] == SORTED_COPY_TOO_LARGE
        assert not native.get("compressed_copy_id")
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "vcf/index", "params": {"vcf_input": str(source)}},
        )
        assert status == 200 and not report["ready"]
        assert report["diagnostics"][0]["message"] == SORTED_COPY_TOO_LARGE
        assert "repair" not in report["diagnostics"][0]


def test_2896_sorted_copy_size_guidance_respects_limit_and_scope(
    tmp_path: Path,
) -> None:
    folder = tmp_path.resolve()
    source = folder / "calls.vcf"
    copy = folder / "calls_sorted.vcf.gz"
    source.write_bytes(b"x" * (3 << 20))
    copy.write_bytes(b"copy")
    guard = PathGuard([folder])
    assert sorted_copy_size_blocker(source, guard) is None
    with source.open("ab") as stream:
        stream.write(b"x")
    assert sorted_copy_size_blocker(source, guard) == SORTED_COPY_TOO_LARGE
    assert sorted_copy_size_blocker(source, PathGuard([], files=[source])) is None
    with read_scope.limited_to_folders([], files=[source]):
        assert sorted_copy_size_blocker(source, guard) is None
    copy.unlink()
    copy.mkdir()
    assert sorted_copy_size_blocker(source, guard) is None


@needs_htslib
def test_2888_library_and_estimate_agree_on_compressed_copy_coverage(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "Sample"
    folder.mkdir()
    outside = tmp_path / "Outside"
    outside.mkdir()
    large = "".join(f"1\t{pos}\t.\tA\tG\t.\tPASS\t.\n" for pos in range(2, 720_000))
    large = _SIMPLE_VCF.replace("length=1000", "length=1000000") + large
    assert len(large) > COPY_BYTES

    def bgzf(text: str) -> bytes:
        plain = tmp_path / "plain.vcf"
        plain.write_text(text, encoding="utf-8")
        packed = tmp_path / "packed.vcf.gz"
        _bgzip_file(plain, packed)
        return packed.read_bytes()

    simple = bgzf(_SIMPLE_VCF)
    other = bgzf(_SIMPLE_VCF.replace("A\tG", "A\tT"))
    unsorted = _SIMPLE_VCF + "1\t1\t.\tA\tG\t.\tPASS\t.\n"
    # Sibling states, and whether native Library readiness counts the copy.
    cases: dict[str, tuple[str, bytes | None, bool]] = {
        "indexed": (_SIMPLE_VCF, simple, True),
        "unindexed": (_SIMPLE_VCF, simple, True),
        "stale": (_SIMPLE_VCF, simple, False),
        "no_eof": (_SIMPLE_VCF, simple[:-28], False),
        "mismatch": (_SIMPLE_VCF, other, False),
        "oversize": (large, bgzf(large), False),
        "linked": (_SIMPLE_VCF, None, False),
        # The identical copy is unsorted too; the sort repair still applies.
        "unsorted": (unsorted, bgzf(unsorted), False),
    }
    sources = {}
    for name, (text, packed, _covered) in cases.items():
        source = folder / f"{name}.vcf"
        source.write_text(text, encoding="utf-8")
        copy = folder / f"{name}.vcf.gz"
        if packed is not None:
            copy.write_bytes(packed)
        sources[name] = source
    for name in ("indexed", "stale"):
        run_command(["tabix", "-p", "vcf", folder / f"{name}.vcf.gz"])
    # Same bytes, but the copy is newer than its index.
    stale = folder / "stale.vcf.gz"
    index_ns = (folder / "stale.vcf.gz.tbi").stat().st_mtime_ns
    os.utime(stale, ns=(index_ns + 10**9, index_ns + 10**9))
    if sys.platform == "win32":
        del cases["linked"]
    else:
        # A link to an identical copy elsewhere isn't a copy beside the file.
        (outside / "elsewhere.vcf.gz").write_bytes(simple)
        (folder / "linked.vcf.gz").symlink_to(outside / "elsewhere.vcf.gz")
    # A catalogued file outside the roots: the identical copy beside it isn't.
    scoped = outside / "scoped.vcf"
    scoped.write_text(_SIMPLE_VCF, encoding="utf-8")
    (outside / "scoped.vcf.gz").write_bytes(simple)
    cases["scoped"] = (_SIMPLE_VCF, simple, False)
    sources["scoped"] = scoped

    with _serve(tmp_path, [folder], browse_roots=[outside]) as client:
        status, listing = client.request("GET", "/browse")
        assert status == 200, listing
        root = listing["entries"][0]["root"]
        _, listing = client.request("GET", f"/browse?root={quote(root, safe='')}")
        entry = next(e for e in listing["entries"] if e["name"] == scoped.name)
        _, library = client.request("GET", "/library?include_unlisted=1")
        status, registered = client.request(
            "POST",
            "/library/register",
            {
                "root": root,
                "path": entry["path"],
                "file_version": entry["file_version"],
                "name": "Scoped",
                "version": library["version"],
            },
        )
        assert status == 200, registered
        status, library = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        files = {file["name"]: file for p in library["people"] for file in p["files"]}
        decisions = {}
        for name in cases:
            source = sources[name]
            native = "compressed_copy_id" in files[source.name]
            status, report = client.request(
                "POST",
                "/estimate",
                {"op": "vcf/index", "params": {"input": str(source)}},
            )
            # /estimate refuses the catalogued file outside its roots outright.
            assert status == (403 if name == "scoped" else 200), report
            copy = source.with_name(f"{source.name}.gz")
            estimate = any(
                item["message"] == compressed_copy_in_use(copy)
                for item in report.get("diagnostics", ())
            )
            decisions[name] = (native, estimate)
        assert decisions == {
            name: (covered, covered) for name, (_t, _p, covered) in cases.items()
        }
        native_repairs = files["unsorted.vcf"]["readiness"]["repairs"]
        assert [repair["op"] for repair in native_repairs] == ["vcf/sort"]
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "vcf/index", "params": {"input": str(sources["unsorted"])}},
        )
        assert status == 200, report
        estimate_repairs = [
            item["repair"]["op"] for item in report["diagnostics"] if "repair" in item
        ]
        assert estimate_repairs == ["vcf/sort"]


@needs_htslib
def test_2888_taken_copy_names_get_a_working_fix_or_guidance(tmp_path: Path) -> None:
    folder = tmp_path / "Sample"
    folder.mkdir()
    other = folder / "other.vcf"
    other.write_text(_SIMPLE_VCF.replace("A\tG", "A\tT"), encoding="utf-8")
    with (folder / "other.vcf.gz").open("wb") as stream:
        run_command(["bgzip", "-c", other], stdout=stream)
    unrelated = (folder / "other.vcf.gz").read_bytes()
    sortable = folder / "sortable.vcf"
    taken = folder / "taken.vcf"
    for source in (sortable, taken):
        source.write_text(_SIMPLE_VCF, encoding="utf-8")
        source.with_name(f"{source.name}.gz").write_bytes(unrelated)
    (folder / "taken_sorted.vcf.gz").write_bytes(unrelated)
    # A matching sorted, indexed sibling without a recorded sort is not a confirmed copy.
    matching = folder / "matching.vcf"
    matching.write_text(_SIMPLE_VCF, encoding="utf-8")
    (folder / "matching.vcf.gz").write_bytes(unrelated)
    fast_bgzip_index_text(folder / "matching_sorted.vcf.gz", _SIMPLE_VCF)
    # Folder permissions only stop a POSIX user who isn't root.
    posix_user = sys.platform != "win32" and os.geteuid() != 0
    locked_folder = folder / "Locked"
    locked = locked_folder / "locked.vcf"
    if posix_user:
        locked_folder.mkdir()
        locked.write_text(_SIMPLE_VCF, encoding="utf-8")
        (locked_folder / "locked.vcf.gz").write_bytes(unrelated)
        locked_folder.chmod(0o555)
    endpoint = "/library?include_unlisted=1"

    def library_files(client: Any) -> dict[str, Any]:
        status, library = client.request("GET", endpoint)
        assert status == 200
        return {file["name"]: file for p in library["people"] for file in p["files"]}

    def index_problem(client: Any, source: Path) -> dict[str, Any]:
        status, report = client.request(
            "POST", "/estimate", {"op": "vcf/index", "params": {"input": str(source)}}
        )
        assert status == 200 and not report["ready"]
        return report["diagnostics"][0]

    try:
        with _serve(tmp_path, [folder]) as client:
            files = library_files(client)
            sort_copy = {
                "op": "vcf/sort",
                "path": str(sortable),
                "params": {"input": str(sortable), "new_copy": True},
            }
            readiness = files["sortable.vcf"]["readiness"]
            assert "already exists" in readiness["index_blocker"]
            assert readiness["repairs"] == [sort_copy]
            problem = index_problem(client, sortable)
            assert problem["message"] == readiness["index_blocker"]
            assert problem["repair"] == sort_copy
            status, estimate = client.request(
                "POST", "/estimate", {"op": "vcf/sort", "params": sort_copy["params"]}
            )
            assert status == 200 and estimate["ready"], estimate

            for name, source in (("taken.vcf", taken), ("matching.vcf", matching)):
                assert "compressed_copy_id" not in files[name]
                readiness = files[name]["readiness"]
                assert readiness["index_blocker"] == COPY_NAMES_TAKEN
                assert "repairs" not in readiness
                problem = index_problem(client, source)
                assert problem["message"] == COPY_NAMES_TAKEN
                assert "repair" not in problem

            status, result = client.request(
                "POST", "/ops/vcf/sort?wait=25", sort_copy["params"]
            )
            assert status == 200 and result["status"] == "succeeded", result
            assert (folder / "sortable.vcf.gz").read_bytes() == unrelated
            # #2896: preflight recognizes the job's copy even before the next Library request.
            problem = index_problem(client, sortable)
            assert "sortable_sorted.vcf.gz" in problem["message"]
            assert "repair" not in problem
            status, library = client.request("GET", endpoint)
            assert status == 200
            files = {f["name"]: f for p in library["people"] for f in p["files"]}
            copy_id = files["sortable_sorted.vcf.gz"]["id"]
            assert files["sortable.vcf"]["compressed_copy_id"] == copy_id
            readiness = files["sortable.vcf"]["readiness"]
            assert "index_blocker" not in readiness and "repairs" not in readiness

            # Assign the copy to someone else without moving it on disk.
            status, moved = client.request(
                "POST",
                f"/library/files/{copy_id}/person",
                {"version": library["version"], "name": "Bob"},
            )
            assert status == 200, moved
            assert (folder / "sortable_sorted.vcf.gz").is_file()
            problem = index_problem(client, sortable)
            assert problem["message"] == COPY_NAMES_TAKEN
            assert "repair" not in problem
            files = library_files(client)
            assert "compressed_copy_id" not in files["sortable.vcf"]
            readiness = files["sortable.vcf"]["readiness"]
            assert readiness["index_blocker"] == COPY_NAMES_TAKEN
            assert "repairs" not in readiness

            if posix_user:
                readiness = files["locked.vcf"]["readiness"]
                assert readiness["index_blocker"] == FOLDER_NOT_WRITABLE
                assert "repairs" not in readiness
                status, report = client.request(
                    "POST",
                    "/estimate",
                    {"op": "vcf/index", "params": {"input": str(locked)}},
                )
                assert status == 200 and not report["ready"]
                problems = [
                    d for d in report["diagnostics"] if d["path"] == str(locked)
                ]
                assert problems
                assert all(
                    d["message"].startswith(FOLDER_NOT_WRITABLE) for d in problems
                )
                assert not any("repair" in d for d in problems)
    finally:
        if posix_user:
            locked_folder.chmod(0o755)


@pytest.mark.parametrize(
    "tail",
    [
        "1\t1\t.\tA\tG\t.\tPASS\t.\n",
        "2\t2\t.\tA\tG\t.\tPASS\t.\n1\t3\t.\tA\tG\t.\tPASS\t.\n",
    ],
    ids=["descending-position", "reopened-contig"],
)
def test_2109_unsorted_plain_vcfs_are_not_offered_for_quick_indexing(
    tmp_path: Path, tail: str
) -> None:
    folder = tmp_path / "Sample"
    folder.mkdir()
    source = folder / "calls.vcf"
    header = _SIMPLE_VCF.replace("#CHROM", "##contig=<ID=2,length=1000>\n#CHROM")
    source.write_text(header + tail, encoding="utf-8")
    endpoint = "/library?include_unlisted=1"
    with _serve(tmp_path, [folder]) as client:
        _, library = client.request("GET", endpoint)
        readiness = library["people"][0]["files"][0]["readiness"]
        assert "quick_compress" not in readiness
        assert readiness["coordinate_sorted"] is False and readiness["quick_sort"]
        assert readiness["repairs"] == [
            {
                "op": "vcf/sort",
                "path": str(source),
                "params": {"input": str(source), "new_copy": True},
            }
        ]
        bgzf_req = {
            "op": "vcf/compress",
            "params": {"input": str(source), "new_copy": True},
        }
        status, response = client.request("POST", "/estimate", bgzf_req)
        assert status == 400
        assert "isn't sorted by position" in response["error"]["message"]
        assert not source.with_suffix(".vcf.gz").exists()

        source.write_text(_SIMPLE_VCF, encoding="utf-8")
        _, library = client.request("GET", endpoint)
        readiness = library["people"][0]["files"][0]["readiness"]
        assert readiness["quick_compress"] and "quick_sort" not in readiness
        status, ready = client.request("POST", "/estimate", bgzf_req)
        assert status == 200 and ready["ready"]


@needs_tools("samtools")
def test_2102_y_haplogroup_preflight_blocks_female_without_starting_analysis(
    tmp_path: Path,
) -> None:
    reads = distributed_alignment(tmp_path / "female.bam", x_depth=4, y_depth=0)
    with _serve(tmp_path, [tmp_path]) as client:
        assets = make_data(tmp_path / "assets")
        params = {
            "input": reads,
            "outdir": str(tmp_path / "output"),
            "tree_file": str(assets / "tree.json"),
            "pos_file": str(assets / "hg38/new_positions.txt"),
        }
        request = {"op": "lineage/y", "params": params}
        status, blocked = client.request("POST", "/estimate", request)
        assert status == 200 and not blocked["ready"]
        row = next(
            item for item in blocked["diagnostics"] if item["code"] == "no_y_chromosome"
        )
        assert row["severity"] == "error" and "from chrX/chrY depth" in row["message"]
        status, forced = client.request(
            "POST", "/estimate", {**request, "params": {**params, "force": True}}
        )
        assert status == 200 and forced["ready"]
        assert any(item["code"] == "y_sex_forced" for item in forced["diagnostics"])
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert not (tmp_path / "output").exists()

        status, refused = client.request("POST", "/ops/lineage/y", params)
        assert (status, refused["error"]["code"]) == (400, row["code"])
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert not (tmp_path / "output" / "yleaf").exists()


@needs_tools("samtools")
def test_2102_y_preflight_does_not_measure_full_low_pass_depth(tmp_path: Path) -> None:
    reads = low_pass_alignment(tmp_path / "female.bam", x_spacing=4000, y_spacing=0)
    with _serve(tmp_path, [tmp_path]) as client:
        assets = make_data(tmp_path / "assets")
        params = {
            "input": reads,
            "outdir": str(tmp_path / "output"),
            "tree_file": str(assets / "tree.json"),
            "pos_file": str(assets / "hg38/new_positions.txt"),
        }
        status, estimate = client.request(
            "POST",
            "/estimate",
            {
                "op": "lineage/y",
                "params": params,
            },
        )
        assert status == 200 and estimate["ready"]
        row = next(
            item for item in estimate["diagnostics"] if item["code"] == "y_sex_unknown"
        )
        assert row["severity"] == "warning" and "thin evidence" in row["message"]
        assert client.request("GET", "/jobs")[1]["jobs"] == []


def _readiness_bam(
    path: Path,
    *,
    sort: str = "coordinate",
    copies: int = 1,
    decoy: bool = False,
    length: int = 1000,
    checksum: str = "",
) -> None:
    if _pysam is not None:
        sq: list[dict[str, Any]] = [
            {"SN": "1", "LN": length, **({"M5": checksum} if checksum else {})}
        ]
        if decoy:
            sq.append({"SN": "decoy", "LN": 2000})
        header = {"HD": {"VN": "1.6", "SO": sort}, "SQ": sq}
        seq = "A" * 150
        qual = _pysam.qualitystring_to_array("I" * 150)
        with _pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for i in range(copies):
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = f"read{i}"
                seg.flag = 0
                seg.reference_id = 0
                seg.reference_start = 19
                seg.mapping_quality = 60
                seg.cigar = ((0, 150),)
                seg.query_sequence = seq
                seg.query_qualities = qual
                out.write(seg)
        return
    sam = path.with_suffix(".sam")
    sam.write_text(
        f"@HD\tVN:1.6\tSO:{sort}\n@SQ\tSN:1\tLN:{length}"
        + (f"\tM5:{checksum}" if checksum else "")
        + "\n"
        + ("@SQ\tSN:decoy\tLN:2000\n" if decoy else "")
        + "".join(
            f"read{i}\t0\t1\t20\t60\t150M\t*\t0\t0\t{'A' * 150}\t{'I' * 150}\n"
            for i in range(copies)
        ),
        encoding="utf-8",
    )
    run_command(["samtools", "view", "-b", "-o", path, sam])


def test_1993_relatedness_preflight_counts_samples_in_a_joint_vcf(
    tmp_path: Path,
) -> None:
    joint = tmp_path / "joint.vcf"
    single = tmp_path / "single.vcf"
    header = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT"
    )
    joint.write_text(header + "\tone\ttwo\n", encoding="utf-8")
    single.write_text(header + "\tone\n", encoding="utf-8")
    with _serve(tmp_path, [tmp_path]) as client:
        for paths, required, ready in (
            ([joint], True, True),
            ([single], True, False),
            ([single, single], True, False),
            ([single], False, True),
        ):
            status, plan = client.request(
                "POST",
                "/estimate",
                {
                    "op": "ancestry/relate",
                    "params": {
                        "inputs": [str(path) for path in paths],
                        "require_pair": required,
                    },
                },
            )
            assert status == 200 and plan["ready"] is ready
            if not ready:
                assert {row["code"] for row in plan["diagnostics"]} == {
                    "relatedness_needs_pair"
                }


@needs_tools("samtools")
def test_2003_preflight_reports_missing_and_stale_index_without_repairing(
    tmp_path: Path,
) -> None:
    reads = tmp_path / "sample.bam"
    _readiness_bam(reads)
    index = Path(f"{reads}.bai")
    with _serve(tmp_path, [tmp_path]) as client:
        status, missing = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/realign",
                "params": {"input": str(reads), "ref": str(tmp_path / "missing.fa")},
            },
        )
        assert status == 200 and not missing["ready"]
        assert missing["diagnostics"][0]["code"] == "reference_missing"
        assert missing["diagnostics"][0]["repair_op"] == "ref/list"
        missing_ref = str(tmp_path / "missing.fa")
        assert missing["diagnostics"][0]["repair"] == {
            "op": "ref/list",
            "path": missing_ref,
            "params": {},
        }
        request = {
            "op": "qc/coverage",
            "params": {"input": str(reads), "quick": True},
        }
        status, unindexed = client.request("POST", "/estimate", request)
        assert status == 200 and not unindexed["ready"]
        validate(unindexed, "Estimate")
        assert unindexed["diagnostics"][0]["repair_op"] == "reads/index"
        assert unindexed["diagnostics"][0]["code"] == "index_missing"
        repair = {
            "op": "reads/index",
            "path": str(reads),
            "params": {"input": str(reads)},
        }
        assert unindexed["diagnostics"][0]["repair"] == repair
        assert not index.exists()
        status, vep = client.request(
            "POST",
            "/estimate",
            {
                "op": "annotate/vep",
                "params": {"input": str(reads), "region": "1:1-100"},
            },
        )
        assert status == 200 and not vep["ready"]
        assert vep["diagnostics"][0]["repair_op"] == "reads/index"

        run_command(["samtools", "index", reads])
        os.utime(index, (1, 1))
        assert client.request("POST", "/estimate", request)[1]["ready"]
        much_larger = tmp_path / "older.bam"
        _readiness_bam(much_larger, copies=4000)
        run_command(["samtools", "index", much_larger, index])
        os.utime(index, (1, 1))
        original = index.read_bytes()
        status, stale = client.request("POST", "/estimate", request)
        assert status == 200 and not stale["ready"]
        assert stale["diagnostics"][0]["code"] == "index_stale"
        assert stale["diagnostics"][0]["repair_op"] == "reads/index"
        assert stale["diagnostics"][0]["repair"] == repair
        assert index.read_bytes() == original
        index.rename(reads.with_suffix(".bai"))
        status, short_index = client.request("POST", "/estimate", request)
        assert status == 200 and not short_index["ready"]
        assert short_index["diagnostics"][0]["code"] == "index_stale"
        assert "repair_op" not in short_index["diagnostics"][0]
        assert "repair" not in short_index["diagnostics"][0]
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@needs_tools("samtools")
def test_2003_preflight_distinguishes_sort_order_and_truncation(tmp_path: Path) -> None:
    reads = tmp_path / "unsorted.bam"
    _readiness_bam(reads, sort="queryname")
    truncated = tmp_path / "truncated.bam"
    truncated.write_bytes(reads.read_bytes()[:-28])
    with _serve(tmp_path, [tmp_path]) as client:
        for path, code, repair in (
            (reads, "alignment_not_coordinate_sorted", "reads/sort"),
            (truncated, "alignment_quickcheck_failed", None),
        ):
            req = {"op": "reads/index", "params": {"input": str(path)}}
            status, body = client.request("POST", "/estimate", req)
            assert status == 200 and not body["ready"]
            issue = body["diagnostics"][0]
            assert issue["code"] == code and issue.get("repair_op") == repair
            assert issue["path"] == str(path)
            if repair:
                assert issue["repair"] == {
                    "op": repair,
                    "path": str(path),
                    "params": {"input": str(path)},
                }
            else:
                assert "repair" not in issue
        assert client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/sort",
                "params": {"input": str(reads)},
            },
        )[1]["ready"]
        _, converted = client.request(
            "POST",
            "/estimate",
            {"op": "reads/convert", "params": {"to": "bam", "input": str(reads)}},
        )
        assert any(
            row.get("repair_op") == "reads/sort" for row in converted["diagnostics"]
        )


@needs_tools("samtools")
def test_2003_preflight_checks_cram_reference_without_indexing_fasta(
    tmp_path: Path,
) -> None:
    source = write_fasta(tmp_path / "original.fa", {"1": "A" * 1000}, assembly="GRCh38")
    wrong = write_fasta(tmp_path / "wrong.fa", {"1": "C" * 1000}, assembly="GRCh38")
    unindexed = tmp_path / "not-indexed.fa"
    unindexed.write_bytes(source.read_bytes())
    bam = tmp_path / "reads.bam"
    _readiness_bam(bam)
    cram = tmp_path / "reads.cram"
    run_command(["samtools", "view", "-C", "-T", source, "-o", cram, bam])
    with _serve(tmp_path, [tmp_path]) as client:

        def result(ref: Path | None) -> dict[str, object]:
            params = {"to": "bam", "input": str(cram)}
            if ref:
                params["ref"] = str(ref)
            status, body = client.request(
                "POST", "/estimate", {"op": "reads/convert", "params": params}
            )
            assert status == 200 and isinstance(body, dict)
            return body

        assert result(source)["ready"]
        assert not result(wrong)["ready"]
        status, wrong_body = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/convert",
                "params": {"to": "bam", "input": str(cram), "ref": str(wrong)},
            },
        )
        assert status == 200
        assert {d["code"]: d.get("repair") for d in wrong_body["diagnostics"]}[
            "reference_mismatch"
        ] == {"op": "ref/list", "path": str(cram), "params": {}}
        unindexed_result = result(unindexed)
        assert unindexed_result["ready"]
        missing_sidecars = next(
            d
            for d in unindexed_result["diagnostics"]
            if d["code"] == "reference_metadata_unavailable"
        )
        assert missing_sidecars["repair"] == {
            "op": "ref/index",
            "path": str(unindexed),
            "params": {"ref": str(unindexed), "download": False},
        }
        assert not Path(f"{unindexed}.fai").exists()
        Path(f"{unindexed}.bwa.pending").mkdir()
        _, unsafe = client.request(
            "POST", "/estimate", {"op": "ref/index", "params": {"ref": str(unindexed)}}
        )
        assert (
            not unsafe["ready"]
            and unsafe["diagnostics"][0]["code"] == "index_destination_unavailable"
        )
        pending = result(unindexed)
        issue = next(
            row
            for row in pending["diagnostics"]
            if row["code"] == "reference_metadata_unavailable"
        )
        assert "repair" not in issue
        source.unlink()
        status, no_fasta = client.request(
            "POST",
            "/estimate",
            {"op": "reads/convert", "params": {"to": "bam", "input": str(cram)}},
        )
        assert status == 200 and no_fasta["ready"]
        assert {d["code"]: d.get("repair") for d in no_fasta["diagnostics"]}[
            "reference_unconfirmed"
        ] == {"op": "ref/list", "path": str(cram), "params": {}}
        index = Path(f"{cram}.crai")
        index.touch()
        status, bad_index = client.request(
            "POST",
            "/estimate",
            {
                "op": "qc/coverage",
                "params": {"input": str(cram), "quick": True},
            },
        )
        assert status == 200 and not bad_index["ready"]
        assert bad_index["diagnostics"][0]["code"] == "index_mismatch"
        assert bad_index["diagnostics"][0]["repair"] == {
            "op": "reads/index",
            "path": str(cram),
            "params": {"input": str(cram)},
        }
        assert not index.stat().st_size
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@needs_tools("samtools", "bgzip")
@pytest.mark.parametrize("sidecar", [".fai", ".dict", ".gzi"])
def test_2003_preflight_targets_a_fasta_missing_one_sidecar(
    _readonly_estimates: tuple[Client, Path], tmp_path: Path, sidecar: str
) -> None:
    client, cases = _readonly_estimates
    tmp_path = cases / tmp_path.name
    tmp_path.mkdir()
    reads = tmp_path / "reads.bam"
    _readiness_bam(reads)
    plain = write_fasta(tmp_path / "reference.fa", {"1": "A" * 1000}, assembly="GRCh38")
    reference = tmp_path / "reference.fa.gz"
    with reference.open("wb") as stream:
        run_command(["bgzip", "-c", plain], stdout=stream)
    run_command(["samtools", "faidx", reference])
    missing = (
        Path(reference_dict_path(reference))
        if sidecar == ".dict"
        else Path(f"{reference}{sidecar}")
    )
    missing.unlink()
    status, result = client.request(
        "POST",
        "/estimate",
        {
            "op": "call/small",
            "params": {"input": str(reads), "ref": str(reference)},
        },
    )
    assert status == 200 and result["ready"]
    issue = next(
        row
        for row in result["diagnostics"]
        if row["code"] == "reference_metadata_unavailable"
    )
    assert missing.name in issue["message"]
    assert issue["repair"] == {
        "op": "ref/index",
        "path": str(reference),
        "params": {"ref": str(reference), "download": False},
    }
    assert not missing.exists()


@needs_tools("samtools")
def test_2003_preflight_offers_reference_lookup_for_a_different_build(
    tmp_path: Path,
) -> None:
    reads = tmp_path / "reads.bam"
    sam = reads.with_suffix(".sam")
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n", encoding="ascii"
    )
    run_command(["samtools", "view", "-b", "-o", reads, sam])
    ref = tmp_path / "other-build.fa"
    ref.touch()
    Path(f"{ref}.fai").write_text("chr1\t249250621\t6\t60\t61\n", encoding="ascii")
    with _serve(tmp_path, [tmp_path]) as client:
        status, result = client.request(
            "POST",
            "/estimate",
            {"op": "call/small", "params": {"input": str(reads), "ref": str(ref)}},
        )
        assert status == 200 and not result["ready"]
        issue = next(
            row for row in result["diagnostics"] if row["code"] == "assembly_mismatch"
        )
        assert issue["repair"] == {
            "op": "ref/list",
            "path": str(reads),
            "params": {},
        }


@needs_tools("samtools")
def test_2003_preflight_names_a_catalog_download_without_authorizing_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = tmp_path / "reads.bam"
    _readiness_bam(reads, length=1051, checksum="a" * 32)
    (tmp_path / "genomes").mkdir()
    with get_config_path().open("a", encoding="utf-8") as settings_file:
        settings_file.write(f"\nreference_library = {json.dumps(str(tmp_path))}\n")
    reload_settings()
    monkeypatch.setattr(
        library_catalog,
        "get_available_genomes",
        lambda: [
            {
                "md5": sequence_signature({"1": 1051}),
                "final": "synthetic.fa",
                "code": "synthetic",
                "url": "https://example.invalid/synthetic.fa",
            },
        ],
    )
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, result = client.request(
            "POST",
            "/estimate",
            {"op": "call/small", "params": {"input": str(reads), "ref": str(tmp_path)}},
        )
        assert status == 200
        issue = next(
            row
            for row in result["diagnostics"]
            if row["code"] == "reference_unconfirmed"
        )
        assert issue["repair"] == {
            "op": "ref/get",
            "path": str(reads),
            "params": {"genome": "synthetic"},
            "requires_consent": True,
        }
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert not list((tmp_path / "genomes").iterdir())
        fasta = tmp_path / "genomes" / "synthetic.fa"
        fasta.write_text(">1\n" + "A" * 1051 + "\n", encoding="ascii")
        status, local = client.request(
            "POST",
            "/estimate",
            {"op": "call/small", "params": {"input": str(reads), "ref": str(tmp_path)}},
        )
        assert status == 200
        issue = next(
            row
            for row in local["diagnostics"]
            if row["code"] == "reference_metadata_unavailable"
        )
        assert issue["repair"] == {
            "op": "ref/index",
            "path": str(fasta),
            "params": {"ref": str(fasta), "download": False},
        }
        Path(reference_dict_path(fasta)).write_text(
            f"@SQ\tSN:1\tLN:1051\tM5:{'b' * 32}\n", encoding="ascii"
        )
        _, rejected = client.request(
            "POST",
            "/estimate",
            {"op": "call/small", "params": {"input": str(reads), "ref": str(tmp_path)}},
        )
        issue = next(
            row
            for row in rejected["diagnostics"]
            if row["code"] == "reference_mismatch"
        )
        assert issue["repair"]["op"] == "ref/list"


@needs_htslib
def test_2003_preflight_hints_for_bgzip_and_truncated_bcf(tmp_path: Path) -> None:
    variants = tmp_path / "variants.vcf"
    variants.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t1\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    bcf = tmp_path / "variants.bcf"
    damaged = tmp_path / "damaged.bcf"
    run_command(["bcftools", "view", "-Ob", "-o", bcf, variants])
    damaged.write_bytes(bcf.read_bytes()[:-28])
    zipped = tmp_path / "ordinary.vcf.gz"
    zipped.write_bytes(gzip.compress(variants.read_bytes()))
    daemon_stderr = tmp_path / "daemon-stderr.log"
    with _serve(tmp_path, [tmp_path], stderr_path=daemon_stderr) as client:
        for path, code, repair in (
            (variants, "variant_not_indexable", "vcf/compress"),
            (zipped, "variant_not_indexable", "vcf/compress"),
            (damaged, "variant_eof_missing", None),
        ):
            started = time.monotonic()
            status, body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "vcf/index",
                    "params": {"vcf_input": str(path)},
                },
            )
            assert status == 200 and not body["ready"], (
                f"{path.name}: {status=}, elapsed={time.monotonic() - started:.3f}s, "
                f"{body=}; daemon stderr:\n"
                f"{daemon_stderr.read_text(encoding='utf-8', errors='replace')}"
            )
            assert body["diagnostics"][0]["code"] == code
            assert body["diagnostics"][0].get("repair_op") == repair
            if repair:
                assert body["diagnostics"][0]["repair"] == {
                    "op": repair,
                    "path": str(path),
                    "params": {"input": str(path), "new_copy": True},
                }
            else:
                assert "repair" not in body["diagnostics"][0]
        _, regional = client.request(
            "POST",
            "/estimate",
            {"op": "annotate/vep", "params": {"input": str(bcf), "region": "1:1-10"}},
        )
        issue = next(
            row for row in regional["diagnostics"] if row["code"] == "index_missing"
        )
        assert issue["severity"] == "error"
        assert issue["repair"] == {
            "op": "vcf/index",
            "path": str(bcf),
            "params": {"input": str(bcf)},
        }


@needs_htslib
@pytest.mark.parametrize(
    ("tail", "code", "detail"),
    [
        (
            "5\t49600000\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\t1/1\n",
            "variant_truncated",
            "5:49,600,000",
        ),
        (
            "6\t2\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\t1/1\n",
            "variant_eof_missing",
            "last declared contig",
        ),
        (
            "6\t2\t.\tA\tG\t.\tPASS\t.\tGT\t0/1",
            "variant_truncated",
            "final record is incomplete",
        ),
    ],
)
def test_1993_index_refuses_missing_bgzf_eof_and_explains_the_tail(
    tmp_path: Path, tail: str, code: str, detail: str
) -> None:
    source = tmp_path / "synthetic.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=5,length=181538259>\n"
        "##contig=<ID=6,length=100>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tONE\tTWO\n" + tail,
        encoding="utf-8",
    )
    _bgzip_file(source, tmp_path / "synthetic.vcf.gz")
    compressed = tmp_path / "synthetic.vcf.gz"
    original = compressed.read_bytes()[:-28]
    compressed.write_bytes(original)
    with _serve(tmp_path, [tmp_path]) as client:
        status, preflight = client.request(
            "POST",
            "/estimate",
            {"op": "vcf/index", "params": {"input": str(compressed)}},
        )
        assert status == 200 and not preflight["ready"]
        [problem] = preflight["diagnostics"]
        assert problem["code"] == code and detail in problem["message"]
        assert "repair_op" not in problem
    result = vcf.index(VcfIndexParams(vcf_input=compressed), check=False)
    assert result.exit_code != 0
    assert result.error and detail in result.error.message
    assert not list(tmp_path.glob("*.tbi")) and not list(tmp_path.glob("*.csi"))
    assert compressed.read_bytes() == original


@needs_tools("bgzip")
@pytest.mark.parametrize(
    ("length", "pos", "later", "info"),
    [
        (",length=156040895", 156030000, ["chrY", "chrM", "chrUn"], "."),
        (",length=156040895", 156040895, [f"alt{i}" for i in range(300)], "."),
        ("", 100, ["chrY", "chrM", "chrUn"], "."),
        (",length=156040895", 100, ["chrY"], "END=156040895"),
    ],
    ids=["empty-chrY", "empty-decoys", "unknown-length", "reference-block"],
)
def test_2104_empty_later_contigs_are_not_alone_evidence_of_a_cut_off(
    _readonly_estimates: tuple[Client, Path],
    tmp_path: Path,
    length: str,
    pos: int,
    later: list[str],
    info: str,
) -> None:
    client, cases = _readonly_estimates
    tmp_path = cases / tmp_path.name
    tmp_path.mkdir()
    source = tmp_path / "calls.vcf"
    source.write_text(
        f"##fileformat=VCFv4.2\n##contig=<ID=chrX{length}>\n"
        + "".join(f"##contig=<ID={name},length=100>\n" for name in later)
        + '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        f"chrX\t{pos}\t.\tA\t<NON_REF>\t.\tPASS\t{info}\n",
        encoding="utf-8",
    )
    _bgzip_file(source, tmp_path / "calls.vcf.gz")
    compressed = tmp_path / "calls.vcf.gz"
    compressed.write_bytes(compressed.read_bytes()[:-28])
    status, preflight = client.request(
        "POST",
        "/estimate",
        {"op": "vcf/index", "params": {"input": str(compressed)}},
    )
    assert status == 200 and not preflight["ready"]
    [problem] = preflight["diagnostics"]
    assert problem["code"] == "variant_eof_missing"
    assert "completeness could not be verified" in problem["message"]


@needs_tools("bgzip")
@pytest.mark.parametrize(
    ("last", "pos", "extra", "code", "detail"),
    [
        (
            "chrY",
            26_600_000,
            {},
            "variant_eof_missing",
            "completeness could not be verified",
        ),
        ("chr5", 49_600_000, {}, "variant_truncated", "chr6"),
        (
            "chrY",
            26_600_000,
            {"large_unplaced": 1_000_001},
            "variant_truncated",
            "large_unplaced",
        ),
    ],
    ids=["male-tail-gap", "interrupted-merge", "large-unplaced-contig"],
)
def test_2104_trailing_grch38_contigs_must_be_substantial_to_suggest_a_cut_off(
    tmp_path: Path, last: str, pos: int, extra: dict[str, int], code: str, detail: str
) -> None:
    contigs = {
        "chr5": 181_538_259,
        "chr6": 170_805_979,
        "chrX": 156_040_895,
        "chrY": 57_227_415,
        "chrM": 16_569,
        "chrUn_KI270442v1": 392_061,
        **extra,
    }
    source = tmp_path / "synthetic.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n"
        + "".join(
            f"##contig=<ID={name},length={length}>\n"
            for name, length in contigs.items()
        )
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(
            f"{name}\t{pos if name == last else 10}\t.\tA\tG\t.\tPASS\t.\n"
            for name in list(contigs)[: list(contigs).index(last) + 1]
        ),
        encoding="utf-8",
    )
    _bgzip_file(source, tmp_path / "synthetic.vcf.gz")
    compressed = tmp_path / "synthetic.vcf.gz"
    compressed.write_bytes(compressed.read_bytes()[:-28])
    # Simulate a verdict persisted by the previous rule for the same file.
    legacy_key = hashlib.sha256(
        os.fsencode(compressed.resolve())
        + b":"
        + repr(file_generation(compressed)).encode()
    ).hexdigest()
    state = tmp_path / "state"
    state.mkdir()
    (state / "library-variant-facts.json").write_text(
        json.dumps({legacy_key: ["variant_truncated", "Old cut-off verdict"]}),
        encoding="utf-8",
    )
    with _serve(tmp_path, [tmp_path]) as client:
        status, preflight = client.request(
            "POST",
            "/estimate",
            {"op": "vcf/index", "params": {"input": str(compressed)}},
        )
        assert status == 200 and not preflight["ready"]
        [problem] = preflight["diagnostics"]
        assert problem["code"] == code and detail in problem["message"]


@needs_htslib
def test_2104_library_diagnoses_only_on_demand_and_remembers_the_file_stamp(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "Sample"
    folder.mkdir()
    inputs = []
    for pos in (1, 2, 3):
        source = folder / f"source-{pos}.vcf"
        source.write_text(
            "##fileformat=VCFv4.2\n##contig=<ID=5,length=50000000>\n##contig=<ID=6,length=100>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tFIXTURE\n"
            f"5\t{pos}\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
            f"6\t{pos}\t.\tA\tC\t.\tPASS\t.\tGT\t0/1\n",
            encoding="utf-8",
        )
        inputs.append(Path(bgzip_index(source)))
    merge = run_command(
        ["bcftools", "merge", "--force-samples", "-Ov", *inputs], capture_output=True
    ).stdout
    prefix, boundary, _ = merge.partition("\n6\t")
    assert boundary
    cut = tmp_path / "prefix.vcf"
    cut.write_text(prefix + "\n", encoding="utf-8")
    combined = folder / "combined.vcf.gz"
    with combined.open("wb") as stream:
        run_command(["bgzip", "-c", cut], stdout=stream)
    combined.write_bytes(combined.read_bytes()[:-28])
    endpoint = "/library?include_unlisted=1"
    with _serve(tmp_path, [folder]) as client:
        _, inventory = client.request("GET", endpoint)
        [person] = inventory["people"]
        files = {file["name"]: file for file in person["files"]}
        suspect = files[combined.name]
        assert suspect["status"] == "needs_fix"
        assert suspect["readiness"]["variant_check_pending"]
        assert "5:3" not in suspect["readiness"]["variant_problem"]
        assert suspect["readiness"]["possible_source_names"] == [
            file.name for file in inputs
        ]
        _, preflight = client.request(
            "POST", "/estimate", {"op": "vcf/index", "params": {"input": str(combined)}}
        )
        assert preflight["diagnostics"][0]["code"] == "variant_truncated"

    with _serve(tmp_path, [folder]) as client:
        _, inventory = client.request("GET", endpoint)
        [person] = inventory["people"]
        files = {file["name"]: file for file in person["files"]}
        suspect = files[combined.name]
        assert "5:3" in suspect["readiness"]["variant_problem"]
        assert "variant_check_pending" not in suspect["readiness"]
        route = f"/library/files/{files[inputs[0].name]['id']}/visibility"
        assert (
            client.request(
                "POST",
                route,
                {"version": inventory["version"], "confirmed": True, "listed": False},
            )[0]
            == 200
        )
        _, inventory = client.request("GET", endpoint)
        [person] = inventory["people"]
        [suspect] = [file for file in person["files"] if file["name"] == combined.name]
        assert "possible_source_names" not in suspect["readiness"]
        combined.write_bytes(combined.read_bytes())
        _, inventory = client.request("GET", endpoint)
        [person] = inventory["people"]
        [replacement] = [
            file for file in person["files"] if file["name"] == combined.name
        ]
        assert replacement["generation"] != suspect["generation"]
        assert replacement["readiness"]["variant_check_pending"]
        assert (
            client.request(
                "POST",
                f"/library/files/{replacement['id']}/visibility",
                {"version": inventory["version"], "confirmed": True, "listed": False},
            )[0]
            == 200
        )
        _, inventory = client.request("GET", endpoint)
        [hidden] = [
            file for file in inventory["unlisted"] if file["name"] == combined.name
        ]
        assert "readiness" not in hidden


@needs_tools("samtools")
@pytest.mark.skipif(os.name == "nt", reason="POSIX folder permissions")
def test_1993_library_does_not_offer_index_writes_in_a_read_only_folder(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "source"
    folder.mkdir()
    reads = folder / "fixture.bam"
    _readiness_bam(reads)
    folder.chmod(0o555)
    try:
        if os.access(folder, os.W_OK):
            pytest.skip("This user can write to a read-only folder")
        with _serve(tmp_path, [folder]) as client:
            _, library = client.request("GET", "/library?include_unlisted=1")
            [file] = [file for person in library["people"] for file in person["files"]]
            assert file["readiness"]["index"] == "missing"
            assert "isn't writable" in file["readiness"]["index_blocker"]
            status, body = client.request(
                "POST",
                "/estimate",
                {"op": "reads/index", "params": {"input": str(reads)}},
            )
            assert status == 200 and not body["ready"]
            assert body["diagnostics"][0]["code"] == "index_destination_unavailable"
    finally:
        folder.chmod(0o755)
    assert not list(folder.glob("*.bai"))


def test_2003_filter_preflight_checks_the_effective_vcf_input(tmp_path: Path) -> None:
    missing = tmp_path / "missing.vcf"
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##reference=GRCh37\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    with _serve(tmp_path, [tmp_path]) as client:
        for params, code in (
            ({}, "missing_input"),
            ({"vcf_input": str(missing)}, "input_unavailable"),
        ):
            status, result = client.request(
                "POST", "/estimate", {"op": "vcf/filter", "params": params}
            )
            assert status == 200 and not result["ready"]
            assert result["diagnostics"][0]["code"] == code
        status, result = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/filter",
                "params": {"vcf_input": str(vcf), "input": str(missing)},
            },
        )
        assert status == 200 and result["ready"]
        assert result["diagnostics"][0]["code"] == "variant_reference_metadata_invalid"
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@needs_tools("samtools")
def test_2003_preflight_accepts_structural_callers_reference_subset(
    tmp_path: Path,
) -> None:
    bam = tmp_path / "reads.bam"
    _readiness_bam(bam, decoy=True)
    fasta = write_fasta(tmp_path / "subset.fa", {"1": "A" * 1000})
    params = {"input": str(bam), "ref": str(fasta)}
    with _serve(tmp_path, [tmp_path]) as client:
        for operation, ready in (("call/cnv", True), ("call/small", False)):
            status, body = client.request(
                "POST", "/estimate", {"op": operation, "params": params}
            )
            assert status == 200 and body["ready"] is ready
        assert "reference_mismatch" in {item["code"] for item in body["diagnostics"]}


@needs_htslib
def test_2003_preflight_checks_additional_merge_inputs(tmp_path: Path) -> None:
    first = tmp_path / "first.vcf"
    second = tmp_path / "second.vcf"
    header = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr20,length={}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    first.write_text(header.format(1000), encoding="utf-8")
    second.write_text(header.format(1001), encoding="utf-8")
    with _serve(tmp_path, [tmp_path]) as client:
        _, plain = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/merge",
                "params": {"vcf_input": str(first), "extra_vcf": [str(second)]},
            },
        )
        assert any(
            row.get("repair_op") == "vcf/compress" for row in plain["diagnostics"]
        )
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/merge",
                "params": {
                    "vcf_input": bgzip_index(first),
                    "extra_vcf": [bgzip_index(second)],
                },
            },
        )
        assert status == 200 and not body["ready"]
        assert (body["diagnostics"][0]["code"], body["diagnostics"][0]["field"]) == (
            "assembly_mismatch",
            "extra_vcf",
        )


@needs_tools("samtools")
def test_2003_trio_preflight_honors_the_proband_override(tmp_path: Path) -> None:
    child = tmp_path / "child.bam"
    _readiness_bam(child)
    request = {
        "op": "vcf/trio",
        "params": {"proband": str(child), "vcf_input": str(tmp_path / "unused.vcf")},
    }
    with _serve(tmp_path, [tmp_path]) as client:
        status, result = client.request("POST", "/estimate", request)
        assert status == 200 and result["ready"]
        child.unlink()
        status, result = client.request("POST", "/estimate", request)
        assert status == 200 and not result["ready"]
        assert result["diagnostics"][0]["field"] == "proband"


@needs_tools("samtools")
def test_1998_realign_preflight_uses_the_actual_output_profile(tmp_path: Path) -> None:
    reads = tmp_path / "sample.bam"
    _readiness_bam(reads, copies=100)
    with _serve(tmp_path, [tmp_path]) as client:
        base = {"input": str(reads)}
        status, bam = client.request(
            "POST", "/estimate", {"op": "reads/realign", "params": base}
        )
        assert status == 200 and bam["ready"] and bam["steps"]
        status, cram = client.request(
            "POST",
            "/estimate",
            {"op": "reads/realign", "params": {**base, "output_profile": "archive"}},
        )
    assert status == 200 and cram["ready"]
    assert 0 < cram["output_bytes"] < bam["output_bytes"]
