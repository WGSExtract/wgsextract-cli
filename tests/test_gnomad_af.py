"""Exercise gnomAD v4.1 setup and annotation against local VCFs (#1419)."""

import gzip
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools
from tests.http_server import serving
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip,
    fast_bgzip_index_text,
    fast_tabix_tsv,
)
from wgsextract_cli import api
from wgsextract_cli.core import gnomad_af, process_registry, utils
from wgsextract_cli.core.utils import run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:
    _pysam = None

pytestmark = [
    needs_tools("bcftools", "bgzip", "tabix"),
    pytest.mark.usefixtures("reuse_tool_versions"),
]

AF_INFO = '##INFO=<ID=AF_joint,Number=A,Type=Float,Description="f">\n'
JOINT_INFO = (
    '##FILTER=<ID=AC0,Description="a">\n'
    f"{AF_INFO}"
    '##INFO=<ID=AF_grpmax_joint,Number=A,Type=Float,Description="m">\n'
    '##INFO=<ID=nhomalt_joint,Number=A,Type=Integer,Description="h">\n'
    '##INFO=<ID=faf95_joint,Number=A,Type=Float,Description="overall">\n'
    '##INFO=<ID=fafmax_faf95_max_joint,Number=A,Type=Float,Description="joint group max">\n'
)


def _install_safe_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never pass in-process handles (pid <= 0) into OS process-tree cleanup."""
    prev_terminate = process_registry.terminate_trees

    def _safe_terminate(processes) -> None:
        real = []
        for proc in processes:
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid <= 0:
                proc.terminate()
            else:
                real.append(proc)
        if real:
            prev_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(gnomad_af, "terminate_trees", _safe_terminate)


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_safe_terminate(monkeypatch)
    install_fast_htslib_queries(monkeypatch)


def _vcf(path: Path, contig: str, body: str, info: str = "") -> Path:
    text = (
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID={contig},length=1000>\n{info}"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n" + body.replace("{c}", contig)
    )
    return Path(fast_bgzip_index_text(f"{path}.gz", text))


def _query(path: Path, fmt: str) -> list[str]:
    tokens = fmt.split(":")
    if path.name.endswith(".vcf.gz") and all(token.startswith("%") for token in tokens):
        rows: list[str] = []
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            for line in stream:
                if line.startswith("#") or not line.strip():
                    continue
                chrom, _pos, vid, _ref, alt, _qual, _flt, info_col = line.rstrip(
                    "\r\n"
                ).split("\t", 8)[:8]
                info_map: dict[str, str] = {}
                if info_col and info_col != ".":
                    for item in info_col.split(";"):
                        if "=" in item:
                            key, val = item.split("=", 1)
                            info_map[key] = val
                parts: list[str] = []
                for token in tokens:
                    name = token[1:]
                    if name == "CHROM":
                        parts.append(chrom)
                    elif name == "ID":
                        parts.append(vid)
                    elif name == "ALT":
                        parts.append(alt)
                    else:
                        parts.append(info_map.get(name, "."))
                rows.append(":".join(parts))
        return rows
    return run_command(
        ["bcftools", "query", "-f", fmt + "\n", str(path)], capture_output=True
    ).stdout.splitlines()


def _tabix_region(path: Path, contig: str, start: int, end: int) -> list[str]:
    if _pysam is not None:
        prev = _pysam.set_verbosity(0)
        try:
            with _pysam.TabixFile(str(path)) as tbx:
                return list(tbx.fetch(contig, start - 1, end))
        finally:
            _pysam.set_verbosity(prev)
    return run_command(
        ["tabix", str(path), f"{contig}:{start}-{end}"], capture_output=True
    ).stdout.splitlines()


@pytest.mark.parametrize(
    "legacy_metadata",
    ["PASS sites with AF_joint > 0", "PASS alleles with AF_joint > 0; table schema 2"],
)
def test_1419_same_columns_do_not_make_old_gnomad_tables_current(
    tmp_path, monkeypatch, legacy_metadata
):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    table = Path(
        fast_tabix_tsv(
            downloads / "gnomad_hg38.tsv.gz",
            f"## gnomAD v4.1 joint exomes+genomes, {legacy_metadata}\n"
            "#CHROM\tPOS\tREF\tALT\tAF\tAF_grpmax_joint\tnhomalt_joint\n"
            "chr1\t100\tC\tT,G\t0.25,0\t0.5,0\t1,0\n",
        )
    )

    sample = _vcf(tmp_path / "sample.vcf", "chr1", "chr1\t100\t.\tC\tT\t.\tPASS\t.\n")
    joint = _vcf(
        tmp_path / "chr1.vcf",
        "chr1",
        "{c}\t100\t.\tC\tT,G\t.\tPASS\t"
        "AF_joint=0.25,0;AF_grpmax_joint=0.5,0;nhomalt_joint=1,0\n",
        JOINT_INFO,
    )
    check = api.DataCheckParams(dataset="gnomad", ref=tmp_path, release="4.1")
    with serving(files={joint.name: joint.read_bytes()}) as server:
        monkeypatch.setattr(
            gnomad_af, "GNOMAD_V4_URL", server.url_for("{contig}.vcf.gz")
        )
        monkeypatch.setattr(gnomad_af, "GNOMAD_V4_CONTIGS", ["chr1"])

        with pytest.raises(
            api.CommandFailed, match=r"needs rebuilding.*data get gnomad --release 4\.1"
        ):
            api.data.check(check)
        result = api.annotate.gnomad(
            api.AnnotateGnomadParams(
                vcf_input=sample, gnomad_file=table, outdir=tmp_path / "out"
            )
        )
        warning = next(w for w in result.warnings if w.code == "gnomad_table_stale")
        assert "data get gnomad --release 4.1" in warning.message
        assert not server.requests

        api.data.get(api.DataGetParams(dataset="gnomad", ref=tmp_path, release="4.1"))
        assert server.get_paths == [joint.name]
        server.requests.clear()
        api.data.check(check)
        assert not server.requests

    assert _tabix_region(table, "chr1", 100, 100) == [
        "chr1\t100\tC\tT\t0.25\t0.5\t1\t."
    ]


def test_1623_gnomad_schema3_works_offline_and_upgrades_with_per_alt_faf95(
    tmp_path, monkeypatch
):
    joint = _vcf(
        tmp_path / "chr1.vcf",
        "chr1",
        "{c}\t100\t.\tC\tT,G,A\t.\tPASS\t"
        "AF_joint=0.25,0.5,0;AF_grpmax_joint=0.4,0.75,0;nhomalt_joint=0,3,0;"
        "faf95_joint=0.2,0.3,0;fafmax_faf95_max_joint=0,.,0\n"
        "{c}\t200\t.\tG\tA\t.\tAC0\tAF_joint=0.1\n"
        "{c}\t300\t.\tTA\tT\t.\tPASS\tAF_joint=0\n",
        JOINT_INFO,
    )
    _vcf(
        tmp_path / "chr2.vcf",
        "chr2",
        "{c}\t50\t.\tA\tG\t.\tPASS\tAF_joint=0.01\n",
        AF_INFO,
    )
    _vcf(tmp_path / "chr3.vcf", "chr3", "", JOINT_INFO)
    files = {path.name: path.read_bytes() for path in tmp_path.glob("chr*.vcf.gz")}
    sample = _vcf(
        tmp_path / "sample.vcf",
        "1",
        "{c}\t100\tm\tC\tG,T,A\t.\tPASS\t.\n"
        "{c}\t200\tf\tG\tA\t.\tPASS\t.\n"
        "{c}\t300\tn\tTA\tT\t.\tPASS\t.\n",
    )
    library = tmp_path / "lib"
    downloads = library / "downloads"
    downloads.mkdir(parents=True)
    table = downloads / "gnomad_hg38.tsv.gz"
    index = downloads / "gnomad_hg38.tsv.gz.tbi"
    check = api.DataCheckParams(dataset="gnomad", ref=library, release="4.1")
    rebuild = api.DataGetParams(dataset="gnomad", ref=library, release="4.1", threads=2)

    def annotate(path: Path, folder: str):
        return api.annotate.gnomad(
            api.AnnotateGnomadParams(
                vcf_input=sample, gnomad_file=path, outdir=tmp_path / folder, max_af=0.2
            )
        )

    with serving(files=files) as server:
        monkeypatch.setattr(
            gnomad_af, "GNOMAD_V4_URL", server.url_for("{contig}.vcf.gz")
        )
        monkeypatch.setattr(gnomad_af, "GNOMAD_V4_CONTIGS", ["chr1", "chr2", "chr3"])
        with pytest.raises(
            api.CommandFailed, match=r"not installed.*data get gnomad --release 4\.1"
        ):
            api.data.check(check)
        fast_bgzip(
            table,
            "## gnomAD v4.1 joint exomes+genomes, PASS alleles with AF_joint > 0; table schema 3\n"
            "#CHROM\tPOS\tREF\tALT\tAF\tAF_grpmax_joint\tnhomalt_joint\n"
            "chr1\t100\tC\tT\t0.25\t0.4\t0\n",
        )
        usable = api.data.check(check)
        warning = next(
            w for w in usable.warnings if w.code == "gnomad_faf95_unavailable"
        )
        assert "data get gnomad --release 4.1" in warning.message
        original = table.read_bytes(), index.read_bytes()
        old_parts = downloads / ".gnomad_hg38_parts_v3"
        old_parts.mkdir()
        (old_parts / "chr1.tsv.gz").write_bytes(
            gzip.compress(b"chr1\t101\tC\tT\t0.1\t0.2\t0\n")
        )

        renamed = downloads / "renamed-archive.tsv.gz"
        renamed.write_bytes(original[0])
        legacy = annotate(renamed, "legacy")
        assert "gnomad_faf95_unavailable" in {w.code for w in legacy.warnings}
        result = tmp_path / "legacy" / "gnomad_annotated.vcf.gz"
        assert _query(result, "%ALT:%GNOMAD_AF")[:3] == ["G:.", "T:0.25", "A:."]
        exported = api.vcf.export(
            api.VcfExportParams(vcf_input=result, outdir=tmp_path / "legacy")
        )
        assert "gnomad_faf95_unavailable" in {w.code for w in exported.warnings}
        assert not server.requests

        server.get_errors["chr3.vcf.gz"] = [503] * 3
        with pytest.raises(api.CommandFailed, match="gnomAD v4.1 setup failed"):
            api.data.get(rebuild)
        assert (table.read_bytes(), index.read_bytes()) == original

        original_replace = Path.replace

        def lock_table(path, target):
            if path == downloads / f"{table.name}.partial" and target == table:
                raise PermissionError("simulated sharing violation")
            return original_replace(path, target)

        server.get_paths.clear()
        with monkeypatch.context() as locked:
            locked.setattr(Path, "replace", lock_table)
            with pytest.raises(api.CommandFailed, match="gnomAD v4.1 setup failed"):
                api.data.get(rebuild)
        assert server.get_paths == ["chr3.vcf.gz"]
        assert (table.read_bytes(), index.read_bytes()) == original

        server.get_paths.clear()
        api.data.get(rebuild)
        assert not server.get_paths
        server.requests.clear()
        index.unlink()
        api.data.check(check)
        assert not server.requests

    assert index.is_file()
    with gzip.open(table, "rt", encoding="utf-8") as f:
        assert f.read().splitlines()[1:] == [
            "#CHROM\tPOS\tREF\tALT\tAF\tAF_grpmax_joint\tnhomalt_joint\tfafmax_faf95_max_joint",
            "chr1\t100\tC\tT\t0.25\t0.4\t0\t0",
            "chr1\t100\tC\tG\t0.5\t0.75\t3\t.",
            "chr2\t50\tA\tG\t0.01\t.\t.\t.",
        ]

    annotate(table, "table")
    fmt = "%CHROM:%ID:%ALT:%GNOMAD_AF:%GNOMAD_POPMAX_AF:%GNOMAD_NHOMALT:%GNOMAD_FAF95"
    annotated = ["1:m:G:0.5:0.75:3:.", "1:m:T:0.25:0.4:0:0"]
    assert _query(tmp_path / "table" / "gnomad_annotated.vcf.gz", fmt) == [
        *annotated,
        "1:m:A:.:.:.:.",
        "1:f:A:.:.:.:.",
        "1:n:T:.:.:.:.",
    ]
    assert _query(tmp_path / "table" / "gnomad_af_lt_0.2.vcf.gz", "%ID") == [
        "m",
        "f",
        "n",
    ]
    # The released joint sites VCF is already split; exercise header mapping on it.
    split_joint = tmp_path / "joint-sites.vcf.gz"
    run_command(
        ["bcftools", "norm", "-m", "-any", "-Oz", "-o", str(split_joint), str(joint)],
        capture_output=True,
    )
    annotate(split_joint, "joint")
    assert _query(tmp_path / "joint" / "gnomad_annotated.vcf.gz", fmt)[:2] == annotated


@needs_tools("samtools")
@pytest.mark.parametrize(
    "split", [True, False], ids=["schema4-biallelic", "legacy-multiallelic"]
)
def test_1623_cold_and_warm_gnomad_match_shifted_indels_with_faf95(
    tmp_path: Path, split: bool
) -> None:
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + "C" + "A" * 999 + "\n", encoding="utf-8")
    if _pysam is not None:
        _pysam.faidx(str(ref))
    else:
        run_command(["samtools", "faidx", str(ref)])
    indels = (
        "1\t10\tAA\tA\t0.01\t0.1\t1\t0.09\n1\t10\tAA\tAAA\t0.02\t0.2\t2\t0.15\n"
        if split
        else "1\t10\tAA\tA,AAA\t0.01,0.02\t0.1,0.2\t1,2\n"
    )
    faf95_col = "\tfafmax_faf95_max_joint" if split else ""
    extra_faf = "\t0.25" if split else ""
    compressed = Path(
        fast_tabix_tsv(
            tmp_path / "joint.tsv.gz",
            f"## gnomAD v4.1 joint exomes+genomes, PASS alleles; table schema {4 if split else 2}\n"
            f"#CHROM\tPOS\tREF\tALT\tAF\tAF_grpmax_joint\tnhomalt_joint{faf95_col}\n"
            f"{indels}1\t50\tG\tT\t0.3\t0.4\t3{extra_faf}\n"
            f"missing\t40\tA\tG\t0.4\t0.5\t4{extra_faf}\n",
        )
    )
    sample = _vcf(
        tmp_path / "sample.vcf",
        "chr1",
        "chr1\t5\tdel\tAA\tA\t.\tPASS\t.\n"
        "chr1\t6\tins\tA\tAA\t.\tPASS\t.\n"
        "chr1\t50\tsnv\tA\tT\t.\tPASS\t.\n",
    )
    data = []
    for folder, cached in (("cold", False), ("warm", True)):
        outdir = tmp_path / folder
        result = api.annotate.gnomad(
            api.AnnotateGnomadParams(
                vcf_input=sample, gnomad_file=compressed, ref=ref, outdir=outdir
            )
        )
        assert result.metrics["annotation_normalization_cache_hit"] is cached
        warnings = {w.code: w.details for w in result.warnings}
        assert warnings["annotation_contigs_not_in_reference"]["contigs"] == "missing"
        assert warnings["annotation_ref_mismatch_excluded"]["count"] == 1
        output = outdir / "gnomad_annotated.vcf.gz"
        with gzip.open(output, "rb") as lines:
            data.append(b"".join(line for line in lines if not line.startswith(b"#")))
        assert sorted(
            _query(output, "%ID:%GNOMAD_AF:%GNOMAD_POPMAX_AF:%GNOMAD_NHOMALT")
        ) == [
            "del:0.01:0.1:1",
            "ins:0.02:0.2:2",
            "snv:.:.:.",
        ]
        if split:
            assert sorted(_query(output, "%ID:%GNOMAD_FAF95")) == [
                "del:0.09", "ins:0.15", "snv:.",
            ]  # fmt: skip
    assert data[0] == data[1]


def test_1419_gnomad_query_launch_failure_reaps_normalizer(tmp_path, monkeypatch):
    launched = []
    original_init = subprocess.Popen.__init__

    def fail_query(process, argv, *args, **kwargs):
        if isinstance(argv, list) and Path(argv[0]).stem == "bcftools":
            if argv[1:2] == ["query"]:
                raise FileNotFoundError("simulated OS launch failure")
            if argv[1:2] == ["norm"]:
                launched.append(process)
        original_init(process, argv, *args, **kwargs)

    with serving(files={"chr1.vcf.gz": b""}) as server:
        monkeypatch.setattr(
            gnomad_af, "GNOMAD_V4_URL", server.url_for("{contig}.vcf.gz")
        )
        monkeypatch.setattr(gnomad_af, "GNOMAD_V4_CONTIGS", ["chr1"])
        monkeypatch.setattr(subprocess.Popen, "__init__", fail_query)
        with pytest.raises(api.CommandFailed, match="gnomAD v4.1 setup failed"):
            api.data.get(
                api.DataGetParams(dataset="gnomad", ref=tmp_path, release="4.1")
            )

        assert not server.get_paths
    assert launched and all(process.poll() is not None for process in launched)
    assert not list(tmp_path.rglob("*.partial"))


def test_2194_gnomad_v4_refuses_symlinked_contig_part_and_partial(
    tmp_path: Path, monkeypatch
) -> None:
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.utils import WGSExtractError

    allowed = tmp_path / "allowed"
    library = allowed / "reference"
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)
    parts_dir = gnomad_af.gnomad_v4_parts_dir(library)
    parts_dir.mkdir(parents=True)
    secret = outside / "secret.txt"
    secret.write_bytes(b"do-not-touch")

    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_CONTIGS", ["chr1"])
    partial = parts_dir / "chr1.tsv.gz.partial"
    try:
        partial.symlink_to(secret)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            pytest.skip("Symlinks require Windows developer mode")
        raise
    with read_scope.limited_to_folders([allowed]):
        with pytest.raises(WGSExtractError, match="symbolic link"):
            gnomad_af.build_gnomad_af(str(library), download=True)
        with pytest.raises(WGSExtractError, match="symbolic link"):
            gnomad_af._stream_gnomad_contig(
                "https://example.invalid/chr1.vcf.bgz",
                str(parts_dir / "chr1.tsv.gz"),
                None,
                lambda _n: None,
                use_mirrors=False,
            )
    assert secret.read_bytes() == b"do-not-touch"
    partial.unlink()

    # Completed contig parts that are symlinks are also refused before concatenation.
    in_scope_part = library / "real_part.tsv.gz"
    in_scope_part.write_bytes(b"fake-bgzf")
    completed = parts_dir / "chr1.tsv.gz"
    completed.symlink_to(in_scope_part)
    with read_scope.limited_to_folders([allowed]):
        with pytest.raises(WGSExtractError, match="symbolic link"):
            gnomad_af.build_gnomad_af(str(library), download=True)
        with pytest.raises(WGSExtractError, match="symbolic link"):
            gnomad_af._open_part_nofollow(completed, write=False)


def test_2364_gnomad_partial_with_another_hard_link_is_not_truncated(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    from wgsextract_cli.core.utils import WGSExtractError

    outside = tmp_path_factory.mktemp("outside") / "secret.txt"
    outside.write_bytes(b"do-not-touch")
    partial = tmp_path / "chr1.tsv.gz.partial"
    try:
        os.link(outside, partial)
    except OSError:
        pytest.skip("hard links are unavailable")

    with pytest.raises(WGSExtractError, match="hard link"):
        gnomad_af._open_part_nofollow(partial, write=True)

    assert outside.read_bytes() == b"do-not-touch"


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
def test_gnomad_symlink_setup_does_not_skip_posix_permission_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses the directory permissions used by this regression")
    symlink_to = Path.symlink_to

    def denied_by_filesystem(path, target, **kwargs):
        parent = path.parent
        mode = parent.stat().st_mode
        parent.chmod(0o555)
        try:
            return symlink_to(path, target, **kwargs)
        finally:
            parent.chmod(mode)

    monkeypatch.setattr(Path, "symlink_to", denied_by_filesystem)
    try:
        with pytest.raises(PermissionError):
            test_2194_gnomad_v4_refuses_symlinked_contig_part_and_partial(
                tmp_path, monkeypatch
            )
    except pytest.skip.Exception:
        pytest.fail("POSIX permission errors must not skip symlink coverage")
