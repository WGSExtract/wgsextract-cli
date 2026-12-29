import gzip
import hashlib
import io
import json
import tarfile
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam
from wgsextract_cli import api
from wgsextract_cli.commands.ref import core_commands
from wgsextract_cli.core import genome_library
from wgsextract_cli.core.gene_map import (
    GeneMap,
    _merge_gene_range,
    gene_coords,
    gene_map_exists,
    resolve_gene_map_reflib,
)
from wgsextract_cli.core.read_inventory import observe_read, resolve_library_reads
from wgsextract_cli.core.ref_library import downloads
from wgsextract_cli.core.ref_library import ncount as reference_ncount
from wgsextract_cli.core.ref_library import resolver as reference_resolver
from wgsextract_cli.core.ref_library.assets import (
    fasta_signature,
    n_count_paths,
    reference_dict_path,
)
from wgsextract_cli.core.ref_library.processing import extract_archive_keep_existing
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import WGSExtractError


@pytest.mark.parametrize(
    ("fasta", "expected"),
    [
        ("/r/hg38.fa", "/r/hg38.dict"),
        ("/r/hg38.fa.gz", "/r/hg38.dict"),
        ("/r/x.fasta.gz", "/r/x.dict"),
        ("/r/GCA_000001405.15_GRCh38.fna.gz", "/r/GCA_000001405.15_GRCh38.dict"),
        ("/r/hs38d1.fna", "/r/hs38d1.dict"),
    ],
)
def test_reference_dict_path_strips_fasta_extension(fasta, expected):
    assert reference_dict_path(fasta) == expected


def test_n_count_paths_honor_outdir():
    assert n_count_paths("/lib/genomes/hs38.fa.gz") == (
        "/lib/genomes/hs38_ncnt.csv",
        "/lib/genomes/hs38_nbin.csv",
    )
    assert n_count_paths("/lib/genomes/dog.fna.gz", "/out") == (
        str(Path("/out", "dog_ncnt.csv")),
        str(Path("/out", "dog_nbin.csv")),
    )


@pytest.mark.parametrize(
    ("name", "rank"),
    [
        ("sample_100_R2.fastq.gz", 1),
        ("sample_R1.fq.gz", 0),
        ("sample.2.fastq", 1),
        ("sample_read1.fastq.gz", 0),
        ("sample_S1_L001_R2_001.fastq.gz", 1),
        ("chr1.fastq.gz", 2),
        ("run_12.fastq.gz", 2),
        ("sample_R2_val_2.fq.gz", 1),  # trim_galore
        ("sample_R1.trimmed.fq.gz", 0),
    ],
)
def test_read_name_reads_mate_marker_tokens(name, rank):
    from wgsextract_cli.core.read_names import read_name

    assert {"r1": 0, "r2": 1, "unlabelled": 2}[read_name(Path(name))[0]] == rank


def test_fastq_pair_keys_keep_run_numbers(tmp_path):
    for name in ["run_10_R1.fastq.gz", "run_10_R2.fastq.gz", "run_20_R1.fastq.gz"]:
        (tmp_path / name).write_text("@r\nA\n+\nI\n", encoding="utf-8")

    result = resolve_library_reads(
        tuple(observe_read(p) for p in sorted(tmp_path.iterdir())), {}
    )
    choices = result.candidates or (result.selected,)

    assert [
        (Path(c.r1.path).name, Path(c.r2.path).name if c.r2 else None) for c in choices
    ] == [
        ("run_10_R1.fastq.gz", "run_10_R2.fastq.gz"),
        ("run_20_R1.fastq.gz", None),
    ]


@pytest.mark.parametrize(
    "pair",
    [
        ("s_R1_val_1.fq.gz", "s_R2_val_2.fq.gz"),
        ("s_R1.trimmed.fq.gz", "s_R2.trimmed.fq.gz"),
        ("s_S1_L001_R1_001.fastq.gz", "s_S1_L001_R2_001.fastq.gz"),
        ("s.1.fq.gz", "s.2.fq.gz"),
    ],
)
def test_fastq_sets_pair_common_mate_naming(tmp_path, pair):
    for name in pair:
        (tmp_path / name).write_text("@r\nA\n+\nI\n", encoding="utf-8")

    result = resolve_library_reads(
        tuple(observe_read(p) for p in sorted(tmp_path.iterdir())), {}
    )
    choices = result.candidates or (result.selected,)

    assert [
        (Path(c.r1.path).name, Path(c.r2.path).name if c.r2 else None) for c in choices
    ] == [pair]


def test_genome_config_rewrite_keeps_unknown_keys(tmp_path):
    (tmp_path / "sample.cram").write_text("x", encoding="utf-8")
    config_path = tmp_path / genome_library.GENOME_CONFIG_NAME
    config_path.write_text('notes = "keep me"\nthreads = 4\n', encoding="utf-8")

    config, _ = genome_library._load_or_create_genome_config(tmp_path)

    assert config["alignment"] == "sample.cram"
    text = config_path.read_text(encoding="utf-8")
    assert 'alignment = "sample.cram"' in text
    assert 'notes = "keep me"' in text
    assert "threads = 4" in text


def test_gene_map_refuses_t2t_instead_of_using_hg19(tmp_path):
    ref_dir = tmp_path / "downloads"
    ref_dir.mkdir()
    (ref_dir / "genes_hg19.tsv").write_text(
        "symbol\tchrom\tstart\tend\nBRCA1\tchr17\t41196312\t41277500\n",
        encoding="utf-8",
    )

    with pytest.raises(WGSExtractError, match="t2t"):
        GeneMap(str(tmp_path)).get_coords("BRCA1", "t2t")
    assert not gene_map_exists(str(tmp_path), "T2Tv20")
    assert GeneMap(str(tmp_path)).get_coords("BRCA1", "GRCh37") == (
        "chr17:41196312-41277500"
    )


def test_gene_coords_says_why_a_gene_cant_be_found(tmp_path):
    with pytest.raises(WGSExtractError, match="data get gene-map"):
        gene_coords(str(tmp_path), "BRCA1", "hg38")
    (tmp_path / "downloads").mkdir()
    (tmp_path / "downloads" / "genes_hg38.tsv").write_text(
        "symbol\tchrom\tstart\tend\nBRCA1\tchr17\t43044295\t43125483\n",
        encoding="utf-8",
    )
    assert gene_coords(str(tmp_path), "brca1", "hg38") == "chr17:43044295-43125483"
    with pytest.raises(WGSExtractError, match="NOTAGENE isn't in the hg38"):
        gene_coords(str(tmp_path), "NOTAGENE", "hg38")


def test_gene_map_library_of_a_catalog_fasta_is_above_genomes(tmp_path):
    # Catalog FASTAs live in <library>/genomes/; data get gene-map installs into <library>.
    fasta = tmp_path / "genomes" / "hs38.fa.gz"
    assert resolve_gene_map_reflib(str(fasta), None) == str(tmp_path)


def test_gene_ranges_never_merge_across_contigs():
    gene = _merge_gene_range(None, "chr2_GL383522v1_alt", 107407, 169031)
    gene = _merge_gene_range(gene, "chr2", 168915498, 169031324)
    gene = _merge_gene_range(gene, "chr2", 168900000, 169000000)
    gene = _merge_gene_range(gene, "chr2_GL383522v1_alt", 1, 2)
    assert gene == ("chr2", 168900000, 169031324)


def test_gene_map_ignores_stale_merged_alt_rows(tmp_path):
    ref_dir = tmp_path / "downloads"
    ref_dir.mkdir()
    (ref_dir / "genes_hg38.tsv").write_text(
        "symbol\tchrom\tstart\tend\n"
        "ABCB11\tchr2_GL383522v1_alt\t107407\t169031324\n"
        "HLA-X\tchr6_GL000250v2_alt\t1000\t5000\n",
        encoding="utf-8",
    )
    gm = GeneMap(str(tmp_path))
    assert gm.get_coords("ABCB11", "hg38") is None
    assert gm.get_coords("HLA-X", "hg38") == "chr6_GL000250v2_alt:1000-5000"


def _header(contigs):
    return "".join(f"@SQ\tSN:{name}\tLN:{length}\n" for name, length in contigs)


@needs_tools("samtools")
def test_header_build_detection_uses_chr1_length(tmp_path):
    t2t = [("chr1", 248387328)] + [(f"chr{i}", 1000) for i in range(2, 26)]
    hg19_wgse = [("chr1", 249250621)] + [(f"chr{i}", 1000) for i in range(2, 26)]
    dog = [(f"NC_0492{i:02d}.1", 1000) for i in range(40)]
    for i, (contigs, expected) in enumerate(
        ((t2t, "t2t"), (hg19_wgse, "hg19"), (dog, None))
    ):
        bam = sam_to_bam(_header(contigs).splitlines(), tmp_path / f"s{i}.bam")
        assert ReferenceLibrary(tmp_path, input_path=bam).build == expected


def _write_fasta_with_fai(path: Path, contigs):
    path.write_text(
        "".join(f">{name}\nACGT\n" for name, _ in contigs), encoding="utf-8"
    )
    Path(str(path) + ".fai").write_text(
        "".join(f"{name}\t{length}\t0\t4\t5\n" for name, length in contigs),
        encoding="utf-8",
    )


def test_annotation_data_resolves_in_a_library_without_a_genome(tmp_path):
    # Annotating a VCF needs no FASTA: a library with only `data get spliceai` (or
    # `data get clinvar`) data must still offer it for the VCF's build.
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    ref = tmp_path / "lib" / "downloads"
    ref.mkdir(parents=True)
    for name in ("spliceai_hg38.vcf.gz", "clinvar_hg38.vcf.gz"):
        (ref / name).write_bytes(b"")

    lib = ReferenceLibrary(str(tmp_path / "lib"), input_path=str(vcf))
    assert (lib.fasta, lib.build) == (None, "hg38")
    assert lib.spliceai_vcf == str(ref / "spliceai_hg38.vcf.gz")
    assert lib.clinvar_vcf == str(ref / "clinvar_hg38.vcf.gz")


def test_reference_library_prefers_fasta_matching_input_signature(tmp_path):
    genomes = tmp_path / "genomes"
    genomes.mkdir()
    _write_fasta_with_fai(genomes / "hg38.fa.gz", [("chr1", 248956422)])
    decoy = [("chr1", 248956422), ("chrUn_JTFH01000001v1_decoy", 25139)]
    _write_fasta_with_fai(genomes / "hs38DH.fa.gz", decoy)
    signature = fasta_signature(str(genomes / "hs38DH.fa.gz"))

    lib = ReferenceLibrary(str(tmp_path), signature, skip_full_search=True)

    assert lib.fasta == str(genomes / "hs38DH.fa.gz")
    assert lib.fai == str(genomes / "hs38DH.fa.gz") + ".fai"
    assert lib.build == "hg38"


def test_reference_beside_the_input_beats_a_library_genome_of_another_build(
    tmp_path,
):
    # The app's test genome ships its own (truncated) hg19 reference, whose
    # header names no build. With hs38 in the library, mt-haplogroup used hs38
    # for the hg19 BAM and Haplogrep found no haplogroup.
    genomes = tmp_path / "lib" / "genomes"
    genomes.mkdir(parents=True)
    _write_fasta_with_fai(genomes / "hs38.fa.gz", [("chr1", 248956422)])
    dataset = tmp_path / "hg19-mini"
    dataset.mkdir()
    mini = [("chr20", 1000001), ("chrY", 500001), ("chrM", 16571)]
    _write_fasta_with_fai(dataset / "hg19-mini.fa.gz", mini)
    bam = dataset / "sample.bam"
    bam.write_bytes(b"")
    signature = fasta_signature(str(dataset / "hg19-mini.fa.gz"))

    lib = ReferenceLibrary(
        str(tmp_path / "lib"), signature, skip_full_search=True, input_path=str(bam)
    )

    assert lib.fasta == str(dataset / "hg19-mini.fa.gz")


def test_reference_library_dict_for_fna_gz_is_not_the_fasta(tmp_path):
    fasta = tmp_path / "GCF_011100685.1_UU_Cfam_GSD_1.0_genomic.fna.gz"
    fasta.write_text(">NC_1\nACGT\n", encoding="utf-8")

    lib = ReferenceLibrary(str(fasta), skip_full_search=True)

    assert lib.fasta == str(fasta)
    assert lib.dict_file is None
    (tmp_path / "GCF_011100685.1_UU_Cfam_GSD_1.0_genomic.dict").write_text(
        "@HD\n", encoding="utf-8"
    )
    lib = ReferenceLibrary(str(fasta), skip_full_search=True)
    assert lib.dict_file == str(
        tmp_path / "GCF_011100685.1_UU_Cfam_GSD_1.0_genomic.dict"
    )


_ETAG = '"v1"'


class _FakeResponse(io.BytesIO):
    """A reply naming its version by ETag; a 206 carries Content-Range."""

    def __init__(self, data: bytes, code: int = 200, content_range: str = ""):
        super().__init__(data)
        self.code = code
        self.headers = Message()
        self.headers["Content-Length"] = str(len(data))
        self.headers["ETag"] = _ETAG
        if content_range:
            self.headers["Content-Range"] = content_range

    def getcode(self):
        return self.code

    def info(self):
        return self.headers


def _http_416(content_range: str) -> HTTPError:
    headers = Message()
    headers["Content-Range"] = content_range
    return HTTPError(
        "https://example.org/f", 416, "Range Not Satisfiable", headers, None
    )


def _record_partial_version(dest: Path, size: int) -> None:
    """The record of https://example.org/f at _ETAG, size bytes long, that a
    download leaves beside its partial."""
    record = {"url_sha256": hashlib.sha256(b"https://example.org/f").hexdigest()}
    record |= {"size": size, "etag": _ETAG, "last_modified": ""}
    Path(f"{dest}.partial.source").write_text(json.dumps(record), encoding="utf-8")


def _no_curl_download(monkeypatch):
    monkeypatch.setattr(
        downloads, "resolve_github_release_asset_sha256", lambda u, **kwargs: None
    )
    monkeypatch.setattr(downloads, "restore_cached_download", lambda *a, **k: False)
    monkeypatch.setattr(downloads, "store_download_in_dev_cache", lambda *a, **k: None)


def test_download_treats_416_for_complete_partial_as_done(tmp_path, monkeypatch):
    _no_curl_download(monkeypatch)
    dest = tmp_path / "file.bin"
    (tmp_path / "file.bin.partial").write_bytes(b"complete")
    _record_partial_version(dest, 8)
    requests = []

    def fake_urlopen(request, timeout):
        requests.append((request.headers.get("Range"), timeout))
        raise _http_416("bytes */8")

    monkeypatch.setattr(downloads, "urlopen", fake_urlopen)

    assert downloads.download_file("https://example.org/f", str(dest))
    assert dest.read_bytes() == b"complete"
    assert not (tmp_path / "file.bin.partial").exists()
    assert requests == [("bytes=8-", downloads.DOWNLOAD_TIMEOUT_SECONDS)]


def test_download_restarts_when_partial_does_not_fit_remote(tmp_path, monkeypatch):
    _no_curl_download(monkeypatch)
    dest = tmp_path / "file.bin"
    (tmp_path / "file.bin.partial").write_bytes(b"0123456789")
    _record_partial_version(dest, 10)
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request.headers.get("Range"))
        if request.headers.get("Range"):
            raise _http_416("bytes */4")
        return _FakeResponse(b"good")

    monkeypatch.setattr(downloads, "urlopen", fake_urlopen)

    assert downloads.download_file("https://example.org/f", str(dest))
    assert dest.read_bytes() == b"good"
    assert calls == ["bytes=10-", None]


class _ShortResponse(_FakeResponse):
    """A body cut off before its Content-Length, as when a server drops the
    connection (http.client then returns the short body without raising)."""

    def __init__(self, data: bytes, length: int, code: int = 200):
        super().__init__(data, code)
        self.headers.replace_header("Content-Length", str(length))


def test_download_416_without_size_asks_the_server_for_it(tmp_path, monkeypatch):
    # Ensembl answers a range past the end with a bare 416 (no Content-Range);
    # a complete 27 GB VEP cache was deleted and fetched again from scratch.
    _no_curl_download(monkeypatch)
    dest = tmp_path / "file.bin"
    (tmp_path / "file.bin.partial").write_bytes(b"complete")
    _record_partial_version(dest, 8)
    methods = []

    def fake_urlopen(request, timeout):
        methods.append(request.get_method())
        if request.get_method() == "HEAD":
            head = _FakeResponse(b"")
            head.headers.replace_header("Content-Length", "8")
            return head
        raise _http_416("")

    monkeypatch.setattr(downloads, "urlopen", fake_urlopen)

    assert downloads.download_file("https://example.org/f", str(dest))
    assert dest.read_bytes() == b"complete"
    assert methods == ["GET", "HEAD"]


def test_download_resumes_a_cut_off_transfer(tmp_path, monkeypatch):
    _no_curl_download(monkeypatch)
    monkeypatch.setattr(downloads.time, "sleep", lambda s: None)
    dest = tmp_path / "file.bin"
    ranges = []

    def fake_urlopen(request, timeout):
        ranges.append(request.headers.get("Range"))
        if request.headers.get("Range") == "bytes=4-":
            return _FakeResponse(b"lete", code=206, content_range="bytes 4-7/8")
        return _ShortResponse(b"comp", length=8)

    monkeypatch.setattr(downloads, "urlopen", fake_urlopen)

    assert downloads.download_file("https://example.org/f", str(dest))
    assert dest.read_bytes() == b"complete"
    assert ranges == [None, "bytes=4-"]


def test_download_gives_up_but_keeps_what_it_has(tmp_path, monkeypatch):
    _no_curl_download(monkeypatch)
    monkeypatch.setattr(downloads.time, "sleep", lambda s: None)
    dest = tmp_path / "file.bin"
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request.headers.get("Range"))
        if request.headers.get("Range"):
            raise TimeoutError("timed out")
        return _ShortResponse(b"comp", length=8)

    monkeypatch.setattr(downloads, "urlopen", fake_urlopen)

    assert not downloads.download_file("https://example.org/f", str(dest))
    assert not dest.exists()
    assert (tmp_path / "file.bin.partial").read_bytes() == b"comp"
    assert len(calls) == downloads.DOWNLOAD_ATTEMPTS


def _tar_with(tmp_path: Path, members: dict[str, bytes]) -> Path:
    archive = tmp_path / "bundle.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return archive


def test_archive_extraction_keeps_existing_and_skips_metadata(tmp_path):
    dest = tmp_path / "lib"
    (dest / "reference").mkdir(parents=True)
    (dest / "reference" / "keep.txt").write_text("local", encoding="utf-8")
    archive = _tar_with(
        tmp_path,
        {
            "reference/keep.txt": b"archive",
            "reference/new.txt": b"new",
            "reference/._new.txt": b"appledouble",
        },
    )

    extract_archive_keep_existing(str(archive), str(dest))

    assert (dest / "reference" / "keep.txt").read_text(encoding="utf-8") == "local"
    assert (dest / "reference" / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (dest / "reference" / "._new.txt").exists()


def test_archive_extraction_rejects_path_traversal(tmp_path):
    archive = _tar_with(tmp_path, {"../escape.txt": b"x"})
    with pytest.raises(WGSExtractError, match="Unsafe path"):
        extract_archive_keep_existing(str(archive), str(tmp_path / "lib"))
    assert not (tmp_path / "escape.txt").exists()


def test_n_count_files_roll_back_together_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_bytes(b">chr1\nNNAA\n")
    counts, bins = map(Path, n_count_paths(str(fasta)))
    counts.write_bytes(b"previous counts")
    bins.write_bytes(b"previous bins")
    replace = Path.replace
    failed = False

    def fail_once(path: Path, target: str | Path) -> Path:
        nonlocal failed
        if Path(target) == bins and not failed:
            failed = True
            raise PermissionError("bins locked")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_once)
    with pytest.raises(PermissionError, match="bins locked"):
        reference_ncount.write_n_count_files(str(fasta), str(counts), str(bins))
    assert counts.read_bytes() == b"previous counts"
    assert bins.read_bytes() == b"previous bins"


def test_n_count_files_match_wgse_layout(tmp_path, monkeypatch):
    monkeypatch.setattr(reference_ncount, "_READ_SIZE", 7)  # force chunk splits
    seq1 = "N" * 400 + "ACGT" * 100 + "NN" + "ACGT" * 25 + "N" * 500
    fasta = tmp_path / "toy.fa.gz"
    lines = [seq1[i : i + 60] for i in range(0, len(seq1), 60)]
    with gzip.open(fasta, "wt", encoding="utf-8") as f:
        # The first read ends at the second '>', within the description.
        f.write(">chrA >300 bp runs\n" + "\n".join(lines) + "\n>chrB\nACGTACGT\n")
    ncnt, nbin = n_count_paths(str(fasta))

    totals = reference_ncount.write_n_count_files(str(fasta), ncnt, nbin)

    assert (totals.sequences, totals.length, totals.n_count) == (2, 1410, 902)
    ncnt_rows = Path(ncnt).read_text(encoding="utf-8").splitlines()
    assert ncnt_rows[0].startswith("#Processing Ref Model: toy.fa.gz with >300bp")
    chr_a = ncnt_rows[2].split("\t")
    assert chr_a[:8] == ["chrA", "1,402", "902", "2", "450", "71", "1", "1"]
    assert ncnt_rows[3].split("\t")[:3] == ["chrB", "8", "0"]
    assert ncnt_rows[4:] == ["#TOTALS:", "2\t1,410\t902\t2\t\t\t1"]
    assert Path(nbin).read_text(encoding="utf-8").splitlines()[2:] == [
        "chrA\t1\t0\t400",
        "chrA\t2\t902\t500",
    ]


def test_count_ns_writes_sidecars_into_explicit_outdir(tmp_path):
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nNNNNACGT\n", encoding="utf-8")
    outdir = tmp_path / "out"

    result = api.ref.check(api.RefCheckParams(ref=fasta, count_ns=True, outdir=outdir))

    assert {o.role: Path(o.path) for o in result.outputs} == {
        "n_counts": outdir / "ref_ncnt.csv",
        "n_bins": outdir / "ref_nbin.csv",
    }
    assert (outdir / "ref_ncnt.csv").is_file()
    assert not (tmp_path / "ref_ncnt.csv").exists()


def test_count_ns_requires_ref():
    with pytest.raises(api.CommandFailed, match="--ref is required"):
        api.ref.check(api.RefCheckParams(count_ns=True))


def test_ref_verify_raises_on_signature_mismatch(tmp_path, monkeypatch):
    fasta = tmp_path / "hg38.fa.gz"
    _write_fasta_with_fai(fasta, [("chr1", 1000)])
    fasta.write_bytes(gzip.compress(fasta.read_bytes()))  # passes the gzip check
    fai = Path(f"{fasta}.fai")
    original = fai.read_text(encoding="utf-8")
    commands = []
    monkeypatch.setattr(core_commands, "verify_dependencies", lambda deps: None)
    monkeypatch.setattr(core_commands, "log_dependency_info", lambda deps: None)

    def fake_run(cmd, **_kw):
        commands.append(cmd)
        if cmd[:2] == ["samtools", "faidx"]:  # a fresh index, same as the existing
            Path(cmd[cmd.index("--fai-idx") + 1]).write_text(original, encoding="utf-8")
            Path(cmd[cmd.index("--gzi-idx") + 1]).write_bytes(b"")

    monkeypatch.setattr(core_commands, "run_command", fake_run)

    with pytest.raises(api.CommandFailed, match="does not match the catalog"):
        api.ref.check(api.RefCheckParams(ref=fasta))
    # The existing index is compared with a fresh one, never rewritten.
    assert "--fai-idx" in commands[-1] and commands[-1][-1] == str(fasta)
    assert fai.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("build_hint_name", ["hg38", None])
def test_microarray_target_prefers_all_snps_tab_over_ysnp_vcf(
    tmp_path, build_hint_name
):
    (tmp_path / "snps_hg38.vcf.gz").write_text("y-snps", encoding="utf-8")
    (tmp_path / "snps_hg19.vcf.gz").write_text("y-snps", encoding="utf-8")
    microarray = tmp_path / "microarray"
    microarray.mkdir()
    for build in ["hg19", "hg38", "GRCh38"]:
        (microarray / f"All_SNPs_{build}_ref.tab.gz").write_text(
            "tab", encoding="utf-8"
        )
    fasta_name = "hg38.fa.gz" if build_hint_name else "ref.fa.gz"
    _write_fasta_with_fai(tmp_path / fasta_name, [("chr1", 248956422)])

    lib = ReferenceLibrary(str(tmp_path))

    assert lib.build == "hg38"
    assert lib.ref_vcf_tab == str(microarray / "All_SNPs_hg38_ref.tab.gz")


def test_target_tab_never_uses_another_builds_file(tmp_path):
    from wgsextract_cli.core.ref_library.assets import find_reference_target_tab

    microarray = tmp_path / "microarray"
    microarray.mkdir()
    (microarray / "All_SNPs_hg19_ref.tab.gz").write_bytes(b"")
    (microarray / "snps_hg38.vcf.gz").write_bytes(b"")

    # snps_hg38.vcf.gz is the bootstrap's Y-SNP set, never a genome-wide target.
    assert find_reference_target_tab(str(tmp_path), "hg38") == ""
    assert find_reference_target_tab(str(tmp_path), "hg19") == str(
        microarray / "All_SNPs_hg19_ref.tab.gz"
    )
    assert find_reference_target_tab(str(tmp_path), "t2t") == ""


def test_fasta_inside_library_genomes_dir_uses_library_root(tmp_path):
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    genomes = tmp_path / "genomes"
    genomes.mkdir()
    fasta = genomes / "hs38.fa.gz"
    fasta.write_bytes(b"")
    (tmp_path / "ploidy.txt").write_text("* * * * 2\n", encoding="utf-8")

    lib = ReferenceLibrary(str(fasta), None)

    assert lib.fasta == str(fasta)
    assert lib.root == str(tmp_path)
    assert lib.ploidy_file == str(tmp_path / "ploidy.txt")


HG19_HEADER = [("chr1", 249250621)] + [(f"chr{i}", 1000) for i in range(2, 26)]


def _hg19_bam(tmp_path, monkeypatch):
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"")
    monkeypatch.setattr(
        reference_resolver, "get_bam_header", lambda path: _header(HG19_HEADER)
    )
    return str(bam)


def test_a_guessed_genome_of_another_build_is_swapped_for_the_inputs(
    tmp_path, monkeypatch
):
    genomes = tmp_path / "lib" / "genomes"
    genomes.mkdir(parents=True)
    _write_fasta_with_fai(genomes / "hs38.fa.gz", [("chr1", 248956422)])
    _write_fasta_with_fai(genomes / "hg19.fa.gz", [("chr1", 249250621)])

    lib = ReferenceLibrary(
        str(tmp_path / "lib"),
        skip_full_search=True,
        input_path=_hg19_bam(tmp_path, monkeypatch),
    )

    assert (lib.fasta, lib.build) == (str(genomes / "hg19.fa.gz"), "hg19")


def test_a_guessed_genome_of_another_build_is_not_used(tmp_path, monkeypatch):
    # Calling variants against the wrong build gives empty or wrong results
    # (no mtDNA haplogroup), so commands must ask for --ref instead.
    genomes = tmp_path / "lib" / "genomes"
    genomes.mkdir(parents=True)
    _write_fasta_with_fai(genomes / "hs38.fa.gz", [("chr1", 248956422)])

    lib = ReferenceLibrary(
        str(tmp_path / "lib"),
        skip_full_search=True,
        input_path=_hg19_bam(tmp_path, monkeypatch),
    )

    assert (lib.fasta, lib.build) == (None, "hg19")


def test_a_reference_the_user_named_is_kept(tmp_path, monkeypatch):
    genomes = tmp_path / "lib" / "genomes"
    genomes.mkdir(parents=True)
    _write_fasta_with_fai(genomes / "hs38.fa.gz", [("chr1", 248956422)])
    _write_fasta_with_fai(genomes / "hg19.fa.gz", [("chr1", 249250621)])

    lib = ReferenceLibrary(
        str(genomes / "hs38.fa.gz"),
        skip_full_search=True,
        input_path=_hg19_bam(tmp_path, monkeypatch),
    )

    assert lib.fasta == str(genomes / "hs38.fa.gz")


def test_a_wrong_build_genome_whose_name_names_no_build_is_not_used(
    tmp_path, monkeypatch
):
    # human_g1k_v37 is GRCh37, but its name says so only to a person: the build
    # comes from its chr1 length. The library's VEP cache is still found.
    genomes = tmp_path / "lib" / "genomes"
    genomes.mkdir(parents=True)
    _write_fasta_with_fai(genomes / "human_g1k_v37.fasta.gz", [("1", 249250621)])
    (tmp_path / "lib" / "vep" / "homo_sapiens" / "115_GRCh38").mkdir(parents=True)
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"")
    hg38 = [("chr1", 248956422)] + [(f"chr{i}", 1000) for i in range(2, 26)]
    monkeypatch.setattr(
        reference_resolver, "get_bam_header", lambda path: _header(hg38)
    )

    lib = ReferenceLibrary(
        str(tmp_path / "lib"), skip_full_search=True, input_path=str(bam)
    )

    assert (lib.fasta, lib.build) == (None, "hg38")
    assert lib.vep_cache == str(tmp_path / "lib" / "vep")


def test_annotation_resolver_ignores_directories(tmp_path):
    from wgsextract_cli.core.ref_library.annotation_resolver import (
        resolve_annotation_file,
    )

    configured = tmp_path / "configured"
    configured.mkdir()
    (tmp_path / "clinvar_hg38.vcf.gz").mkdir()
    usable = tmp_path / "clinvar.vcf.gz"
    usable.touch()
    assert resolve_annotation_file(
        str(configured), "clinvar", [".vcf.gz"], [[str(tmp_path)]], "hg38"
    ) == str(usable)


def test_bgz_fasta_description_and_dictionary(tmp_path):
    from wgsextract_cli.core.ref_library.assets import _fasta_description

    fasta = tmp_path / "local.fa.bgz"
    fasta.write_bytes(gzip.compress(b">chr1 GRCh38 reference\nACGT\n", mtime=0))
    assert _fasta_description(fasta) == "GRCh38 reference"


def test_bgz_dictionary_suffix():
    assert reference_dict_path("local.fa.bgz") == "local.dict"


def test_damaged_chry_dictionary_does_not_confirm_candidate(tmp_path):
    from wgsextract_cli.core.ref_library.assets import _candidate_confirms_chry_m5

    fasta = tmp_path / "renamed.fa"
    fasta.with_suffix(".dict").write_bytes(b"\xff")
    assert not _candidate_confirms_chry_m5(str(fasta), "a" * 32, None)


def test_mitochondrial_md5_ignores_quoted_description():
    from wgsextract_cli.core.ref_library.mitochondrial import header_md5

    header = (
        "##contig=<ID=chrM,length=16569,md5="
        + "a" * 32
        + ',Description="source,md5='
        + "b" * 32
        + ', note">'
    )
    assert header_md5(header, "chrM") == "a" * 32


def test_partial_vcf_header_requires_present_contigs(tmp_path):
    from wgsextract_cli.core.ref_library.needs import _compatible_vcf_fasta

    for name, lengths in [("a", "chr1\t10\n"), ("b", "chr1\t10\nchr2\t20\n")]:
        (tmp_path / f"{name}.fa").touch()
        (tmp_path / f"{name}.fa.fai").write_text(lengths)
    assert _compatible_vcf_fasta(
        [tmp_path], {"chr1": 10}, ["chr1", "chr2"], None, "Chr"
    ) == str(tmp_path / "b.fa")


@pytest.mark.parametrize("files", [[1], "chain", None, {"chain": 1}])
def test_malformed_bootstrap_file_entries(tmp_path, files):
    from wgsextract_cli.core.ref_library.processing import missing_shipped_resources

    (tmp_path / "bootstrap_manifest.json").write_text(json.dumps({"files": files}))
    assert missing_shipped_resources(str(tmp_path)) == []


def test_size_probe_handles_excessive_content_length(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from wgsextract_cli.core.ref_library import remote_sizes

    @contextmanager
    def response(*args, **kwargs):
        yield SimpleNamespace(headers={"Content-Length": "9" * 4301})

    monkeypatch.setattr(remote_sizes, "http_response", response)
    assert remote_sizes.probe_size("https://example.org/ref.fa.gz") is None


def _microarray_v1_archive(tmp_path):
    from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME
    from wgsextract_cli.core.microarray.all_sites import BUILD_TAGS, all_sites_name

    archive = tmp_path / BOOTSTRAP_FILENAME
    names = ["raw_file_templates/head/MyHeritage_V3.csv"]
    names.extend(
        "all_sites/" + all_sites_name(tag, prefixed) + suffix
        for tag in BUILD_TAGS.values()
        for prefixed in (True, False)
        for suffix in ("", ".tbi")
    )
    with tarfile.open(archive, "w") as tar:
        for name in names:
            info = tarfile.TarInfo("microarray/" + name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    return archive


def test_microarray_incomplete_extraction_has_no_marker(tmp_path, monkeypatch):
    from wgsextract_cli.core.ref_library import processing

    if __import__("os").name == "nt":
        pytest.skip("POSIX symlink fixture")
    sites = tmp_path / "microarray" / "all_sites"
    sites.mkdir(parents=True)
    (sites / "All_SNPs_GRCh38_chr.tab.gz").symlink_to(sites / "missing")
    _microarray_v1_archive(tmp_path)
    monkeypatch.setattr(processing, "verify_download_sha256", lambda *args: True)
    assert not processing.install_microarray_pack(str(tmp_path))
    assert not (tmp_path / "microarray" / processing._MICROARRAY_PACK_MARKER).exists()
    assert not processing.microarray_pack_installed(str(tmp_path))


def test_microarray_v1_archive_installs_and_remains_installed(tmp_path, monkeypatch):
    from wgsextract_cli.core.ref_library import processing

    _microarray_v1_archive(tmp_path)
    monkeypatch.setattr(processing, "verify_download_sha256", lambda *args: True)
    assert processing.install_microarray_pack(str(tmp_path))
    assert (tmp_path / "microarray" / processing._MICROARRAY_PACK_MARKER).is_file()
    assert processing.microarray_pack_installed(str(tmp_path))


def test_microarray_shipped_marker_remains_recognized(tmp_path):
    from wgsextract_cli.core.ref_library import processing

    root = tmp_path / "microarray"
    (root / "raw_file_templates").mkdir(parents=True)
    (root / "all_sites").mkdir()
    (root / processing._MICROARRAY_PACK_MARKER).write_text("complete\n")
    assert processing.microarray_pack_installed(str(tmp_path))


def test_bgz_legacy_dictionary_and_ncounts_remain_readable(tmp_path):
    from wgsextract_cli.core.ref_library.assets import sequence_dictionary
    from wgsextract_cli.core.ref_library.removal import genome_paths

    fasta = tmp_path / "ref.fa.bgz"
    fasta.touch()
    legacy = Path(str(fasta) + ".dict")
    legacy.write_text("@SQ\tSN:chr1\tLN:4\n", encoding="utf-8")
    counts = tuple(str(fasta) + suffix for suffix in ("_ncnt.csv", "_nbin.csv"))
    for name in counts:
        Path(name).write_text("counts\n", encoding="utf-8")
    assert reference_dict_path(fasta) == str(legacy)
    assert sequence_dictionary(fasta) == [{"SN": "chr1", "LN": "4"}]
    assert n_count_paths(fasta) == counts
    canonical = tmp_path / "ref.dict"
    canonical.write_text("@SQ\tSN:chr2\tLN:8\n")
    assert reference_dict_path(fasta) == str(canonical)
    assert {legacy, canonical} <= set(genome_paths(fasta))
    assert n_count_paths(fasta, tmp_path / "outputs") == (
        str(tmp_path / "outputs/ref_ncnt.csv"),
        str(tmp_path / "outputs/ref_nbin.csv"),
    )


def test_3161_default_fasta_skips_directory(tmp_path):
    from wgsextract_cli.core.constants import REF_GENOME_FILENAMES
    from wgsextract_cli.core.ref_library.resolver import default_reference_fasta

    name = next(iter(REF_GENOME_FILENAMES.values()))
    (tmp_path / name).mkdir()
    fasta = tmp_path / "genomes" / name
    fasta.parent.mkdir()
    fasta.write_text(">chr1\nACGT\n")
    assert default_reference_fasta(tmp_path) == str(fasta)
