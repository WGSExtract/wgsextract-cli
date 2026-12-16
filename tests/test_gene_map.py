"""Gene map download, parsing, loading and deletion, with the UCSC download faked."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_htslib
from tests.http_server import serving
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core import gene_map as gm
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.gene_map import (
    GENE_MAP_URLS,
    GeneMap,
    are_gene_maps_installed,
    delete_gene_maps,
    download_gene_maps,
    gene_map_exists,
)
from wgsextract_cli.core.gene_models import (
    read_transcripts,
    source_note,
    transcripts_path,
)

_BGZF_MAX_BLOCK = 65280
_SUPPORTED_SPAWN_KEYS = frozenset(
    {"stdout", "stderr", "stdin", "text", "encoding", "errors", "env", "cwd"}
)
_TABIX_REGION_RE = re.compile(r"^([^:,\s]+):([1-9][0-9]*)-([1-9][0-9]*)$")
_PYSAM_LOCK = threading.Lock()


def _bgzf_block(data: bytes) -> bytes:
    compressor = zlib.compressobj(1, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = compressor.compress(data) + compressor.flush()
    bsize = 18 + len(compressed) + 8 - 1
    header = (
        b"\x1f\x8b\x08\x04"
        + b"\x00\x00\x00\x00"
        + b"\x00\xff"
        + struct.pack("<H", 6)
        + b"BC"
        + struct.pack("<HH", 2, bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data))
    return header + compressed + trailer


def _write_bgzf(data: bytes, stream: Any) -> None:
    for offset in range(0, len(data), _BGZF_MAX_BLOCK):
        stream.write(_bgzf_block(data[offset : offset + _BGZF_MAX_BLOCK]))
    stream.write(_bgzf_block(b""))
    stream.flush()


def _is_bgzf_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            fixed = stream.read(12)
            if len(fixed) < 12 or fixed[:4] != b"\x1f\x8b\x08\x04":
                return False
            xlen = struct.unpack("<H", fixed[10:12])[0]
            extra = stream.read(xlen)
            if len(extra) < xlen:
                return False
    except OSError:
        return False
    pos = 0
    while pos + 4 <= len(extra):
        si1, si2, slen = (
            extra[pos],
            extra[pos + 1],
            struct.unpack("<H", extra[pos + 2 : pos + 4])[0],
        )
        pos += 4
        if pos + slen > len(extra):
            return False
        if si1 == ord("B") and si2 == ord("C") and slen == 2:
            return True
        pos += slen
    return False


class _BgzfStdinBuffer(io.BytesIO):
    def __init__(self, on_close: Any) -> None:
        super().__init__()
        self._on_close = on_close
        self._flushed = False

    def close(self) -> None:
        if not self._flushed:
            self._flushed = True
            payload = self.getvalue()
            super().close()
            self._on_close(payload)
        else:
            super().close()


class _InProcessBgzfWriterProcess:
    def __init__(self, stdout_stream: Any, *, capture_stderr: bool) -> None:
        self.pid = 0
        self.returncode: int | None = None
        self.stdout = None
        self.stderr = io.BytesIO(b"") if capture_stderr else None
        self._done = threading.Event()
        self._stdout_stream = stdout_stream
        self.stdin = _BgzfStdinBuffer(self._finish)

    def _finish(self, payload: bytes) -> None:
        try:
            _write_bgzf(payload, self._stdout_stream)
            self.returncode = 0
        except OSError as exc:
            if self.stderr is not None:
                self.stderr = io.BytesIO(str(exc).encode("utf-8", "replace"))
            self.returncode = 1
        finally:
            self._done.set()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(["bgzip", "-c"], timeout or 0)
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        if not self._done.is_set():
            self.returncode = -15
            self._done.set()

    def kill(self) -> None:
        if not self._done.is_set():
            self.returncode = -9
            self._done.set()

    def __enter__(self) -> _InProcessBgzfWriterProcess:
        return self

    def __exit__(self, *args: object) -> None:
        if not self.stdin.closed:
            self.stdin.close()
        self.wait()


class _InProcessCompletedProcess:
    def __init__(
        self, returncode: int, stdout: str | bytes | None, stderr: str | bytes | None
    ) -> None:
        self.pid = 0
        self.returncode = returncode
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self._stdout = stdout
        self._stderr = stderr

    def poll(self) -> int:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return self.returncode

    def communicate(
        self, input: str | bytes | None = None, timeout: float | None = None
    ) -> tuple[str | bytes | None, str | bytes | None]:
        del input, timeout
        return self._stdout, self._stderr

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def _valid_env_and_cwd(
    kwargs: Mapping[str, Any],
) -> tuple[Mapping[str, str], Path | None] | None:
    env = kwargs.get("env")
    if not (
        isinstance(env, Mapping)
        and isinstance(env.get("PATH"), str)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    ):
        return None
    cwd = kwargs.get("cwd")
    if cwd is None:
        return env, None
    if not (isinstance(cwd, str) and bool(cwd) and Path(cwd).is_dir()):
        return None
    return env, Path(cwd)


def _resolve_executable(
    exe: str, env_path: str, resolved_cwd: Path | None
) -> str | None:
    cwd_differs = (
        resolved_cwd is not None and resolved_cwd.resolve() != Path.cwd().resolve()
    )
    if cwd_differs and not os.path.isabs(exe):
        if os.name == "nt" or os.path.dirname(exe):
            return None
        entries = env_path.split(os.pathsep) if env_path else [""]
        if any(not entry or not os.path.isabs(entry) for entry in entries):
            return None
    located = shutil.which(exe, path=env_path)
    return os.path.realpath(located) if located else None


def _is_positive_ascii_int(value: str) -> bool:
    return value.isascii() and value.isdigit() and int(value) >= 1


def _is_bgzip_compress_args(args: Sequence[str]) -> bool:
    if args == ["-c"]:
        return True
    if (
        len(args) == 3
        and args[0] == "-c"
        and args[1] == "-@"
        and _is_positive_ascii_int(args[2])
    ):
        return True
    return (
        len(args) == 3
        and args[0] == "-@"
        and _is_positive_ascii_int(args[1])
        and args[2] == "-c"
    )


def _resolve_target(raw: str, resolved_cwd: Path | None) -> Path:
    target = Path(raw)
    if resolved_cwd is not None and not target.is_absolute():
        return resolved_cwd / target
    return target


@pytest.fixture(autouse=True)
def _in_process_gene_map_htslib(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    try:
        import pysam
    except ImportError:
        pysam = None

    real_bgzip = shutil.which("bgzip")
    real_bgzip_path = os.path.realpath(real_bgzip) if real_bgzip else None
    real_tabix = shutil.which("tabix")
    real_tabix_path = os.path.realpath(real_tabix) if real_tabix else None
    if real_bgzip_path is None and real_tabix_path is None:
        return
    real_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Any,
        *,
        new_group: bool = True,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            factory is None
            and isinstance(command, (list, tuple))
            and len(command) >= 2
            and isinstance(command[0], str)
            and all(isinstance(part, str) for part in command)
            and set(kwargs).issubset(_SUPPORTED_SPAWN_KEYS)
        ):
            checked = _valid_env_and_cwd(kwargs)
            if checked is not None:
                env, resolved_cwd = checked
                resolved_exe = _resolve_executable(
                    command[0], env["PATH"], resolved_cwd
                )
                args = list(command[1:])
                if (
                    real_bgzip_path is not None
                    and resolved_exe == real_bgzip_path
                    and not kwargs.get("text")
                    and kwargs.get("encoding") is None
                    and kwargs.get("errors") is None
                    and _is_bgzip_compress_args(args)
                    and kwargs.get("stdin") is subprocess.PIPE
                    and kwargs.get("stderr") in (None, subprocess.PIPE)
                ):
                    stdout_stream = kwargs.get("stdout")
                    if hasattr(stdout_stream, "write") and not isinstance(
                        stdout_stream, (int, bool)
                    ):
                        return _InProcessBgzfWriterProcess(
                            stdout_stream,
                            capture_stderr=kwargs.get("stderr") is subprocess.PIPE,
                        )
                if (
                    pysam is not None
                    and real_tabix_path is not None
                    and resolved_exe == real_tabix_path
                    and kwargs.get("stdin") is None
                ):
                    text_mode = bool(kwargs.get("text"))
                    stdout_opt = kwargs.get("stdout")
                    stderr_opt = kwargs.get("stderr")
                    if (
                        len(args) == 4
                        and args[:3] == ["-f", "-p", "bed"]
                        and stdout_opt in (None, subprocess.DEVNULL, subprocess.PIPE)
                        and (
                            stderr_opt in (None, subprocess.DEVNULL, subprocess.PIPE)
                            or (type(stderr_opt) is int and stderr_opt >= 0)
                        )
                        and (
                            (
                                kwargs.get("encoding", "utf-8") == "utf-8"
                                and kwargs.get("errors", "replace") == "replace"
                            )
                            if text_mode
                            else (
                                kwargs.get("encoding") is None
                                and kwargs.get("errors") is None
                            )
                        )
                    ):
                        target = _resolve_target(args[3], resolved_cwd)
                        if target.is_file() and _is_bgzf_file(target):
                            try:
                                with _PYSAM_LOCK:
                                    pysam.tabix_index(
                                        str(target), preset="bed", force=True
                                    )
                            except Exception:
                                pass
                            else:
                                empty = "" if text_mode else b""
                                return _InProcessCompletedProcess(
                                    0,
                                    empty if stdout_opt is subprocess.PIPE else None,
                                    empty if stderr_opt is subprocess.PIPE else None,
                                )
                    if (
                        len(args) == 2
                        and text_mode
                        and kwargs.get("encoding", "utf-8") == "utf-8"
                        and kwargs.get("errors", "replace") == "replace"
                        and stdout_opt is subprocess.PIPE
                        and stderr_opt is subprocess.PIPE
                        and "," not in args[1]
                    ):
                        match = _TABIX_REGION_RE.match(args[1])
                        if match is not None:
                            chrom, start_s, end_s = match.groups()
                            start_1, end_1 = int(start_s), int(end_s)
                            target = _resolve_target(args[0], resolved_cwd)
                            if (
                                start_1 <= end_1
                                and target.is_file()
                                and Path(f"{target}.tbi").is_file()
                                and _is_bgzf_file(target)
                            ):
                                try:
                                    with (
                                        _PYSAM_LOCK,
                                        pysam.TabixFile(str(target)) as tb,
                                    ):
                                        if chrom in tb.contigs:
                                            lines = list(
                                                tb.fetch(chrom, start_1 - 1, end_1)
                                            )
                                        else:
                                            lines = None
                                except Exception:
                                    lines = None
                                if lines is not None:
                                    out = (
                                        "".join(f"{line}\n" for line in lines)
                                        if lines
                                        else ""
                                    )
                                    return _InProcessCompletedProcess(0, out, "")
        return real_spawn(
            self, key, command, new_group=new_group, factory=factory, **kwargs
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    install_session_probe_cache(monkeypatch, tmp_path_factory, trusted_spawns=(_spawn,))


def _refgene_row(symbol, chrom, tx_start, tx_end):
    """A refGene.txt line: chrom, txStart, txEnd and name2 at columns 2, 4, 5, 12."""
    cols = ["0", "NM_1", chrom, "+", str(tx_start), str(tx_end), *["0"] * 6, symbol]
    return "\t".join([*cols, "cmpl", "cmpl", "0,\n"])


REFGENE = "".join(
    [
        _refgene_row("BRCA1", "chr17", 43044294, 43125364),
        _refgene_row("BRCA1", "chr17", 43044294, 43170245),  # longer isoform
        _refgene_row("Kcnq2", "chr20", 63400000, 63472677),
        _refgene_row("HLA-A", "chr6_GL000251v2_alt", 1000, 5000),
        _refgene_row("HLA-A", "chr6", 29941259, 29945884),
        _refgene_row("SHOX", "chrX", 624343, 659411),
        _refgene_row("SHOX", "chrY", 624343, 659411),  # PAR copy: first contig wins
        "too\tfew\tcolumns\n",
    ]
)


REFGENE_GZ = gzip.compress(REFGENE.encode(), compresslevel=1)


@pytest.fixture
def ucsc(monkeypatch):
    """Serve payloads[build] (bytes, or None to fail) as that build's refGene."""
    urls = {url: build for build, url in GENE_MAP_URLS.items()}
    payloads: dict[str, bytes | None] = dict.fromkeys(GENE_MAP_URLS, REFGENE_GZ)

    def download(url, dest, progress_callback=None, cancel_event=None, **_kwargs):
        data = payloads[urls[url]]
        if data is None:
            return False
        Path(dest).write_bytes(data)
        return True

    monkeypatch.setattr(gm, "download_file", download)
    return payloads


def _tsv(lib: Path, build: str) -> list[str]:
    return (
        (lib / "downloads" / f"genes_{build}.tsv")
        .read_text(encoding="utf-8")
        .splitlines()
    )


def test_1901_refgene_download_rejects_changed_upstream_without_replacing_map(
    tmp_path, monkeypatch
):
    original = gzip.compress(REFGENE.encode())
    with serving(None) as server:
        for build in GENE_MAP_URLS:
            name = f"{build}/refGene.txt.gz"
            server.files[name] = original
            monkeypatch.setitem(GENE_MAP_URLS, build, server.url_for(name))
        assert download_gene_maps(str(tmp_path))
        before = _tsv(tmp_path, "hg38")
        manifest = tmp_path / "downloads" / "refGene_hg38.txt.gz.download.json"
        assert (
            json.loads(manifest.read_text(encoding="utf-8"))["sha256"]
            == hashlib.sha256(original).hexdigest()
        )

        server.files["hg38/refGene.txt.gz"] = gzip.compress(
            _refgene_row("BRCA1", "chr17", 1, 200).encode()
        )
        assert not download_gene_maps(str(tmp_path))
        assert _tsv(tmp_path, "hg38") == before


def test_download_builds_sorted_merged_gene_maps(tmp_path, ucsc):
    assert not are_gene_maps_installed(str(tmp_path))
    assert download_gene_maps(str(tmp_path))
    assert are_gene_maps_installed(str(tmp_path))
    assert sorted(
        p.name for p in (tmp_path / "downloads").iterdir() if p.suffix != ".guard"
    ) == [
        "genes_hg19.tsv",
        "genes_hg38.tsv",
        "transcripts_hg19.bed.gz",
        "transcripts_hg19.bed.gz.tbi",
        "transcripts_hg38.bed.gz",
        "transcripts_hg38.bed.gz.tbi",
    ]
    assert _tsv(tmp_path, "hg38")[0] == "symbol\tchrom\tstart\tend"
    assert [line.split("\t")[0] for line in _tsv(tmp_path, "hg38")[1:]] == [
        "BRCA1",
        "HLA-A",
        "KCNQ2",
        "SHOX",
    ]
    genes = GeneMap(str(tmp_path))
    assert genes.get_coords("brca1", "GRCh38").startswith("chr17:4304429")
    assert genes.get_coords("BRCA1", "hg38").endswith("-43170245")
    assert genes.get_coords("HLA-A", "hg38").startswith("chr6:")
    assert genes.get_coords("SHOX", "hg19").startswith("chrX:")


def _transcript_row(accession, symbol, chrom, exons, cds=(0, 0)):
    """A refGene.txt line with its exons and CDS (0-based, half-open)."""
    starts = "".join(f"{a}," for a, _ in exons)
    ends = "".join(f"{b}," for _, b in exons)
    cols = ["0", accession, chrom, "-", str(exons[0][0]), str(exons[-1][1]),
            str(cds[0]), str(cds[1]), str(len(exons)), starts, ends, "0", symbol]  # fmt: skip
    return "\t".join([*cols, "cmpl", "cmpl", "0,\n"])


@needs_htslib
def test_1166_download_keeps_indexed_transcript_models(tmp_path, ucsc):
    # The gene page and the viewer read exons from these, by region, offline.
    ucsc["hg38"] = gzip.compress(
        (
            _transcript_row(
                "NM_2", "BRCA1", "chr17", [(100, 200), (300, 450)], (150, 400)
            )
            + _transcript_row("NR_1", "BRCA1", "chr17", [(120, 200)])
            + _transcript_row("NM_9", "BRCA1", "chr17_KI270_alt", [(100, 200)])
            + _transcript_row("NM_3", "TP53", "chr17", [(5000, 5100)])
            + _refgene_row("BROKEN", "chr17", 10, 20)  # exons outside the span
        ).encode()
    )
    assert download_gene_maps(str(tmp_path))
    path = transcripts_path(str(tmp_path), "hg38")
    assert path is not None
    assert "refGene" in source_note(path)
    rows = [
        r
        for r in gzip.decompress(path.read_bytes()).decode().splitlines()
        if r[0] != "#"
    ]
    # contract: igv splits BED columns on any white space, so the name has none.
    assert [r.split("\t")[3] for r in rows][:2] == ["BRCA1|NM_2", "BRCA1|NR_1"]
    coding, noncoding = read_transcripts(path, "chr17", 0, 1000, "brca1")
    assert (coding.accession, coding.exons, coding.cds) == (
        "NM_2",
        ((100, 200), (300, 450)),
        (150, 400),
    )
    assert (noncoding.accession, noncoding.cds) == ("NR_1", None)
    assert read_transcripts(path, "chr17", 0, 1000, "TP53") == []
    assert [
        t.accession for t in read_transcripts(path, "chr17", 4000, 6000, "TP53")
    ] == ["NM_3"]


def test_gene_region_is_one_based(tmp_path, ucsc):
    ucsc["hg38"] = gzip.compress(_refgene_row("TINY", "chr1", 100, 200).encode())
    assert download_gene_maps(str(tmp_path))
    assert GeneMap(str(tmp_path)).get_coords("TINY", "hg38") == "chr1:101-200"


def test_one_failed_build_fails_the_download_but_keeps_the_other(tmp_path, ucsc):
    ucsc["hg19"] = None
    assert not download_gene_maps(str(tmp_path))
    assert gene_map_exists(str(tmp_path), "hg38")
    assert not gene_map_exists(str(tmp_path), "hg19")
    assert not are_gene_maps_installed(str(tmp_path))


def test_non_gzip_download_writes_no_gene_map(tmp_path, ucsc):
    ucsc["hg38"] = b"<html>404</html>"
    assert not download_gene_maps(str(tmp_path))
    assert not gene_map_exists(str(tmp_path), "hg38")
    assert gene_map_exists(str(tmp_path), "hg19")


def test_truncated_download_fails_cleanly(tmp_path, ucsc):
    whole = gzip.compress((REFGENE * 50).encode())
    ucsc["hg38"] = whole[: len(whole) // 2]
    assert not download_gene_maps(str(tmp_path))
    assert not gene_map_exists(str(tmp_path), "hg38")


class _CancelAfter:
    """A cancel event that reports set from its nth check on."""

    def __init__(self, n: int) -> None:
        self.checks, self.n = 0, n

    def is_set(self) -> bool:
        self.checks += 1
        return self.checks >= self.n


@pytest.mark.parametrize("n", [1, 2, 3])
def test_cancelled_download_writes_no_gene_map(tmp_path, ucsc, n):
    # Checks: before downloading, after downloading, then while parsing.
    assert not download_gene_maps(str(tmp_path), cancel_event=_CancelAfter(n))
    assert not list((tmp_path / "downloads").glob("genes_*.tsv"))
    if n == 2:
        assert not [
            p for p in (tmp_path / "downloads").iterdir() if p.suffix != ".guard"
        ]


def test_delete_removes_both_maps(tmp_path, ucsc):
    assert not delete_gene_maps("")
    assert download_gene_maps(str(tmp_path))
    assert delete_gene_maps(str(tmp_path))
    assert not [p for p in (tmp_path / "downloads").iterdir() if p.suffix != ".guard"]
    assert delete_gene_maps(str(tmp_path))  # nothing to delete is still success


def test_delete_reports_a_map_it_cannot_remove(tmp_path):
    (tmp_path / "downloads" / "genes_hg38.tsv").mkdir(parents=True)
    (tmp_path / "downloads" / "genes_hg19.tsv").write_text(
        "symbol\tchrom\tstart\tend\n", encoding="utf-8"
    )
    assert not delete_gene_maps(str(tmp_path))
    assert not (tmp_path / "downloads" / "genes_hg19.tsv").exists()


def test_gene_map_falls_back_to_microarray_and_caches(tmp_path):
    micro = tmp_path / "microarray" / "genes_hg19.tsv"
    micro.parent.mkdir()
    micro.write_text(
        "symbol\tchrom\tstart\tend\nAPOE\t19\t45409011\t45412650\nNOEND\t19\t5\t\n",
        encoding="utf-8",
    )
    assert gene_map_exists(str(tmp_path), "GRCh37")
    assert not gene_map_exists(str(tmp_path), "T2Tv20")
    assert not gene_map_exists(None)
    genes = GeneMap(str(tmp_path))
    assert genes.get_coords("apoe", "hg19") == "19:45409011-45412650"
    assert genes.get_coords("NOEND", "hg19") is None
    micro.unlink()
    assert genes.load("hg19")  # served from memory
    assert genes.get_coords("APOE", "hg19") == "19:45409011-45412650"
    assert genes.get_coords("APOE", "hg38") is None  # no hg38 map anywhere


def test_malformed_gene_map_loads_nothing(tmp_path, caplog):
    tsv = tmp_path / "downloads" / "genes_hg38.tsv"
    tsv.parent.mkdir()
    tsv.write_text(
        "symbol\tchrom\tstart\tend\nBRCA1\tchr17\tforty\t43125364\n", encoding="utf-8"
    )
    assert GeneMap(str(tmp_path)).get_coords("BRCA1", "hg38") is None
    assert "Failed to load gene map" in caplog.text
