"""Reading a bgzipped, tabix-indexed VCF at a list of sites only (issue 629:
per-run gnomAD and SpliceAI for `health acmg`), from a local server standing in
for gnomAD's bucket (the network is the boundary) or a local file. The VCF is
made with the real bgzip and tabix: two contigs over many 16 kb windows and
BGZF blocks, with records dense in places and sparse in others."""

import bisect
import contextlib
import os
import random
import shutil
from pathlib import Path

import pytest

from tests import http_server
from tests.htslib_helpers import needs_htslib
from tests.http_server import serving
from tests.vcf_pipeline_helpers import fast_bgzip_index
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.tabix_sites import ByteSource, TabixFile
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = needs_htslib

HEADER = (
    "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=20000000>\n"
    "##contig=<ID=chr2,length=20000000>\n"
    '##INFO=<ID=X,Number=1,Type=String,Description="padding">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
)


def _records(contig: str, count: int, rng: random.Random) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    append = found.append
    choice = rng.choice
    randbytes = rng.randbytes
    steps = (0, 1, 1, 2, 3, 40, 900)
    prefix = f"{contig}\t"
    mid = "\t.\tA\tG\t.\tPASS\tX="
    pos = 0
    for _ in range(count):
        pos += choice(steps)  # several alleles at a position too
        if pos < 1:
            pos = 1
        append((contig, pos, f"{prefix}{pos}{mid}{randbytes(100).hex()}"))
    return found


@pytest.fixture(scope="module")
def indexed(tmp_path_factory):
    """The bgzipped VCF and its index as bytes, and its records."""
    rng = random.Random(629)
    records = _records("chr1", 100000, rng) + _records("chr2", 300, rng)
    bgzip = get_tool_path("bgzip")
    tabix = get_tool_path("tabix")
    assert bgzip is not None and tabix is not None

    def _build(staging: Path) -> None:
        plain = staging / "sites.vcf"
        plain.write_bytes(
            (HEADER + "".join(line + "\n" for *_, line in records)).encode("utf-8")
        )
        out = staging / "sites.vcf.gz"
        threads = str(min(4, os.cpu_count() or 1))
        with out.open("wb") as sink:
            run_command([bgzip, "-@", threads, "-c", str(plain)], stdout=sink)
        plain.unlink()
        run_command([tabix, "-f", "-p", "vcf", str(out)])

    cache_root = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "tabix-sites"),
        b"tabix-sites-v1",
        source_files=(Path(__file__),),
        tools=(bgzip, tabix),
        names=("sites.vcf.gz", "sites.vcf.gz.tbi"),
        build=_build,
    )
    workdir = tmp_path_factory.mktemp("tabix")
    vcf = workdir / "sites.vcf.gz"
    shutil.copy2(cache_root / "sites.vcf.gz", vcf)
    shutil.copy2(cache_root / "sites.vcf.gz.tbi", Path(f"{vcf}.tbi"))
    try:
        yield vcf, records
    finally:
        global _CONTIG_INDEX_CACHE
        if _CONTIG_INDEX_CACHE is not None and _CONTIG_INDEX_CACHE[0] is records:
            _CONTIG_INDEX_CACHE = None


@pytest.fixture(scope="module")
def _indexed_bytes(indexed):
    """Read the module VCF and TBI once and cache their real MD5 ETags for RangeServer."""
    vcf, _ = indexed
    vcf_bytes = vcf.read_bytes()
    tbi_bytes = Path(f"{vcf}.tbi").read_bytes()
    real_etag = http_server._etag
    vcf_etag = real_etag(vcf_bytes)
    tbi_etag = real_etag(tbi_bytes)

    def _cached_etag(data: bytes) -> str:
        if data is vcf_bytes:
            return vcf_etag
        if data is tbi_bytes:
            return tbi_etag
        return real_etag(data)

    http_server._etag = _cached_etag
    try:
        yield vcf_bytes, tbi_bytes
    finally:
        http_server._etag = real_etag


_CONTIG_INDEX_CACHE: (
    tuple[object, dict[str, tuple[list[int], list[bytes], bool]]] | None
) = None


def _contig_index(records) -> dict[str, tuple[list[int], list[bytes], bool]]:
    global _CONTIG_INDEX_CACHE
    if _CONTIG_INDEX_CACHE is not None and _CONTIG_INDEX_CACHE[0] is records:
        return _CONTIG_INDEX_CACHE[1]
    grouped: dict[str, tuple[list[int], list[bytes], bool]] = {}
    for contig, pos, line in records:
        entry = grouped.get(contig)
        if entry is None:
            grouped[contig] = ([pos], [line.encode()], True)
        else:
            positions, encoded, is_sorted = entry
            if is_sorted and pos < positions[-1]:
                grouped[contig] = (positions, encoded, False)
            positions.append(pos)
            encoded.append(line.encode())
    _CONTIG_INDEX_CACHE = (records, grouped)
    return grouped


def _sites(records, rng: random.Random, count: int) -> list[tuple[int, int]]:
    """Sites on chr1: some at records, some between them, past the last one too."""
    chr1 = [pos for contig, pos, _ in records if contig == "chr1"]
    picked = {(p - 1, p + 1) for p in rng.sample(chr1, count)}
    picked |= {(p, p) for p in rng.sample(range(1, chr1[-1] + 2000), count)}
    picked.add((chr1[-1], chr1[-1] + 5000))
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(picked):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(hi, merged[-1][1]))
        else:
            merged.append((lo, hi))
    return merged


def _expected(records, sites, contig="chr1") -> list[bytes]:
    if not sites:
        return []
    entry = _contig_index(records).get(contig)
    if entry is None:
        return []
    positions, encoded, is_sorted = entry
    if not is_sorted:
        return [
            line
            for pos, line in zip(positions, encoded, strict=True)
            if any(lo <= pos <= hi for lo, hi in sites)
        ]
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(sites):
        if hi < lo:
            continue
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(hi, merged[-1][1]))
        else:
            merged.append((lo, hi))
    result: list[bytes] = []
    for lo, hi in merged:
        start = bisect.bisect_left(positions, lo)
        stop = bisect.bisect_right(positions, hi)
        result.extend(encoded[start:stop])
    return result


@pytest.mark.parametrize("remote", [True, False], ids=["http", "local file"])
def test_records_at_the_sites_are_those_of_the_whole_file_from_far_fewer_bytes(
    indexed, _indexed_bytes, remote
):
    vcf, records = indexed
    vcf_bytes, tbi_bytes = _indexed_bytes
    sites = _sites(records, random.Random(1), 20)
    server_ctx = (
        serving(None, {"s.vcf.gz": vcf_bytes, "s.vcf.gz.tbi": tbi_bytes})
        if remote
        else contextlib.nullcontext()
    )
    with server_ctx as server:
        if server is not None:
            server.etags = True
            location = server.url_for("s.vcf.gz")
        else:
            location = str(vcf)
        file = TabixFile(location)

        found = file.records_at("chr1", sites, workers=4)

        assert found == _expected(records, sites)
        assert file.header().decode() == HEADER
        assert file.bytes_read < vcf.stat().st_size / 3
        # A site past chr1's last record reads none of chr2's.
        assert not any(line.startswith(b"chr2") for line in found)


def test_a_contig_with_no_records_at_its_sites_still_has_a_first_record(indexed):
    vcf, records = indexed
    file = TabixFile(str(vcf))
    assert file.records_at("chr2", [(1, 1)]) == []
    first = next(line for contig, _, line in records if contig == "chr2")
    assert file.first_record("chr2") == first.encode()


@pytest.mark.parametrize(
    "newline", ["\n", "\r\n", "mixed"], ids=["lf", "crlf", "mixed"]
)
def test_1507_dense_local_lookup_keeps_pos_order_and_duplicate_records(
    tmp_path: Path, newline: str
) -> None:
    # Both an END span and multiple REF bases can overlap a target whose
    # position is different. Neither should be added to the site database.
    variants = (
        (101, "chr1\t101\tspan\tA\t<DEL>\t.\tPASS\tEND=500"),
        (198, "chr1\t198\tdel\tAAA\tA\t.\tPASS\t."),
        (200, "chr1\t200\tins\tA\tAT\t.\tPASS\t."),
        (200, "chr1\t200\tins\tA\tAT\t.\tPASS\t."),
        (200, "chr1\t200\tsnv\tA\tG\t.\tPASS\t."),
        (350, "chr1\t350\tcontained\tA\tT\t.\tPASS\t."),
        (600, "chr1\t600\tlast\tA\tC\t.\tPASS\t."),
        (650, "chr1\t650\toutside\tA\tG\t.\tPASS\t."),
    )
    plain = tmp_path / "sites.vcf"
    header = HEADER.replace(
        "#CHROM", '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n#CHROM'
    )
    lines = [
        (
            line + ("\r" if newline == "\r\n" or (newline == "mixed" and i % 2) else "")
        ).encode()
        for i, (_, line) in enumerate(variants)
    ]
    plain.write_bytes(header.encode() + b"\n".join(lines) + b"\n")
    vcf = fast_bgzip_index(plain)
    sites = [(p, p) for p in range(200, 601, 2)]
    staged: list[bytes] = []
    TabixFile(vcf).records_at("chr1", sites, on_group=staged.extend, sweep_dir=tmp_path)
    expected = [
        line
        for (pos, _), line in zip(variants, lines, strict=True)
        if (pos, pos) in sites
    ]
    assert staged == expected == TabixFile(vcf).records_at("chr1", sites)


def test_1507_dense_local_lookup_seeks_near_targets_in_a_multiblock_vcf(
    indexed: tuple[Path, list[tuple[str, int, str]]], tmp_path: Path
) -> None:
    vcf, variants = indexed
    positions = {
        pos
        for chrom, pos, _ in variants
        if chrom == "chr1" and 6_000_000 < pos < 6_050_000
    }
    sites = [(pos, pos) for pos in sorted(positions)]
    reader = TabixFile(str(vcf))

    found = reader.records_at("chr1", sites, sweep_dir=tmp_path)

    assert found == [
        line.encode()
        for chrom, pos, line in variants
        if chrom == "chr1" and pos in positions
    ]
    assert reader.bytes_read < vcf.stat().st_size / 5


def test_629_windows_stat_and_fstat_difference_does_not_change_the_source(
    indexed: tuple[Path, list[tuple[str, int, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    vcf, records = indexed
    fstat = os.fstat

    def descriptor_stat(fd: int) -> os.stat_result:
        stat = fstat(fd)
        values = list(stat)
        # Windows pathname and descriptor queries need not agree on the
        # device ID or whether ctime is creation time or metadata-change time.
        values[2] = stat.st_dev ^ 1
        values[9] += 1
        return os.stat_result(
            values,
            {
                "st_atime_ns": stat.st_atime_ns,
                "st_mtime_ns": stat.st_mtime_ns,
                "st_ctime_ns": stat.st_ctime_ns + 1_000_000_000,
            },
        )

    monkeypatch.setattr(os, "fstat", descriptor_stat)
    file = TabixFile(str(vcf))
    sites = _sites(records, random.Random(4), 5)
    assert file.header().decode() == HEADER
    assert file.records_at("chr1", sites, workers=2) == _expected(records, sites)


def test_a_server_that_answers_a_range_with_the_whole_file_is_an_error(
    indexed, _indexed_bytes
):
    # A file replaced during a run is answered whole (If-Range); its records
    # must not be mixed with the old one's.
    _, records = indexed
    vcf_bytes, tbi_bytes = _indexed_bytes
    with serving(
        None,
        {"s.vcf.gz": vcf_bytes, "s.vcf.gz.tbi": tbi_bytes},
    ) as server:
        server.etags = True
        file = TabixFile(server.url_for("s.vcf.gz"))
        assert file.index.contigs  # read before the file changes
        server.ignore_ranges = True
        with pytest.raises(WGSExtractError, match="changed during the run"):
            file.records_at("chr1", _sites(records, random.Random(2), 5))


def test_damaged_block_diagnostic_omits_redirect_query():
    with serving(b"damaged BGZF") as server:
        server.etags = True
        server.redirects["public"] = server.url_for("file?signature=example")
        with pytest.raises(WGSExtractError, match="no valid BGZF block") as error:
            TabixFile(server.url_for("public")).header()
        assert "signature=example" not in str(error.value)


def test_missing_index_diagnostic_omits_query():
    with serving(files={"file": b"data"}) as server:
        server.etags = True
        source = TabixFile(server.url_for("file?signature=example"))
        server.statuses["file"] = 404
        with pytest.raises(WGSExtractError, match="no tabix index") as error:
            source.first_record("chr1")
        assert "signature=example" not in str(error.value)


def test_a_damaged_block_holding_a_sites_records_is_an_error(
    indexed, _indexed_bytes, tmp_path
):
    _, records = indexed
    vcf_bytes, tbi_bytes = _indexed_bytes
    data = bytearray(vcf_bytes)
    middle = len(data) // 2
    data[middle] ^= 0xFF  # inside some block's compressed records
    damaged = tmp_path / "damaged.vcf.gz"
    damaged.write_bytes(bytes(data))
    Path(f"{damaged}.tbi").write_bytes(tbi_bytes)
    chr1 = [pos for contig, pos, _ in records if contig == "chr1"]
    with pytest.raises(WGSExtractError, match="no valid BGZF block"):
        # Every record's site: one of them is in the damaged block.
        TabixFile(str(damaged)).records_at("chr1", [(chr1[0], chr1[-1])])


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"ETag": 'W/"weak"'},
        {"ETag": "unquoted"},
        {"Last-Modified": "not a date"},
    ],
)
def test_629_unversioned_remote_file_is_refused_before_range_reads(headers):
    with serving(b"source") as server:
        server.headers["source"] = headers
        with pytest.raises(WGSExtractError, match="validator"):
            TabixFile(server.url_for("source"))
        assert not server.gets()


@pytest.mark.parametrize("replace", [True, False], ids=["replacement", "in-place"])
def test_629_changed_local_source_cannot_mix_releases(
    _indexed_bytes, tmp_path, replace
):
    vcf_bytes, tbi_bytes = _indexed_bytes
    local = tmp_path / "source.vcf.gz"
    local.write_bytes(vcf_bytes)
    Path(f"{local}.tbi").write_bytes(tbi_bytes)
    # A release file predates the run; on Windows an edit within the same
    # clock tick as its creation would leave its mtime unchanged.
    old = local.stat().st_mtime_ns - 10**9
    os.utime(local, ns=(old, old))
    file = TabixFile(str(local))
    file.header()
    if replace:
        other = tmp_path / "replacement"
        other.write_bytes(vcf_bytes)
        other.replace(local)
    else:
        with local.open("r+b") as output:
            output.write(b"changed")
    with pytest.raises(WGSExtractError, match="changed during the run"):
        file.records_at("chr1", [(100, 100)])


def test_629_local_index_symlink_cannot_escape_read_scope(
    indexed, _indexed_bytes, tmp_path
):
    vcf, _ = indexed
    vcf_bytes, _ = _indexed_bytes
    local = tmp_path / "source.vcf.gz"
    local.write_bytes(vcf_bytes)
    Path(f"{local}.tbi").symlink_to(Path(f"{vcf}.tbi"))
    with read_scope.limited_to(lambda p: Path(p).resolve().is_relative_to(tmp_path)):
        file = TabixFile(str(local))
        with pytest.raises(WGSExtractError, match="outside the folders"):
            file.records_at("chr1", [(100, 100)])


def test_629_range_reads_honor_proxy_configuration(
    indexed, _indexed_bytes, monkeypatch
):
    _, records = indexed
    vcf_bytes, tbi_bytes = _indexed_bytes
    files = {"source": vcf_bytes, "source.tbi": tbi_bytes}
    # A proxy receives an absolute URL. The fixture server accepts its path;
    # origin.invalid is deliberately unreachable without the proxy.
    with serving(None, files) as proxy:
        proxy.etags = True
        monkeypatch.setenv("http_proxy", proxy.base.rsplit("/", 1)[0])
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.setenv("NO_PROXY", "")
        file = TabixFile(f"http://origin.invalid{proxy.prefix}source")
        sites = _sites(records, random.Random(3), 5)
        assert file.records_at("chr1", sites, workers=2) == _expected(records, sites)
        assert proxy.gets()


def test_1741_byte_source_follows_head_and_range_redirects():
    with serving(b"0123456789") as entry, serving(b"0123456789") as target:
        entry.etags = target.etags = True
        entry.redirects["initial"] = entry.url_for("ranges")
        source = ByteSource(entry.url_for("initial"))
        entry.redirects["ranges"] = target.url_for("final")

        assert source.read(2, 6) == b"2345"
        assert entry.raw_requests[1][:2] == ("HEAD", entry.prefix + "ranges")
        assert target.gets() == ["bytes=2-5"]
        assert target.raw_requests[0][2]["If-Range"] == source.etag


@pytest.mark.parametrize("failure", ["construction", "start"])
def test_3157_local_sweep_reaps_decompressor_when_watcher_fails(
    tmp_path, monkeypatch, failure
):
    import subprocess
    import sys
    import threading

    from wgsextract_cli.core import _tabix_sweep

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], stdout=subprocess.PIPE
    )

    def unavailable(*args, **kwargs):
        raise RuntimeError("no thread capacity")

    monkeypatch.setattr(_tabix_sweep, "popen", lambda *args, **kwargs: proc)
    if failure == "construction":
        monkeypatch.setattr(_tabix_sweep, "context_thread", unavailable)
    else:
        watcher = threading.Thread()
        monkeypatch.setattr(watcher, "start", unavailable)
        monkeypatch.setattr(_tabix_sweep, "context_thread", lambda **kwargs: watcher)
    try:
        with (tmp_path / "input").open("w+b") as source:
            with pytest.raises(RuntimeError, match="no thread capacity"):
                _tabix_sweep.sweep_local(
                    "bgzip",
                    source,
                    0,
                    "chr1",
                    [(1, 2)],
                    tmp_path,
                    lambda rows: None,
                    threading.Event(),
                )
        assert proc.poll() is not None
        assert proc.stdout.closed
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()
