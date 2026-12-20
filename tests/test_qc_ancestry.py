"""`ancestry admixture` (#620): admixture-style proportions from reads, calls or a
microarray file, against the pinned ancestry reference."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import shutil
from collections.abc import Callable, Iterator
from contextvars import Context
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import numpy as np
import pytest

from tests.fake_tool_launchers import python_tool, require_bare_name_fakes
from tests.htslib_helpers import needs_htslib
from tests.microarray_template_cache import (
    packaged_templates as packaged_templates,
)
from tests.server_helpers import _serve
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.ancestry.admixture import _confidence
from wgsextract_cli.core import (
    ancestry,
    ancestry_reference,
    personal_report,
    sample_workspace,
)
from wgsextract_cli.core.config import read_toml
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.microarray import revisions
from wgsextract_cli.core.result_card import render_card
from wgsextract_cli.core.result_files import FileRecord
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.server.job_record import Job, save_record

pytestmark = pytest.mark.usefixtures("reuse_tool_versions", "_fast_htslib")

TRUTH = [0.6, 0.3, 0.1, 0.0, 0.0, 0.0, 0.0]


def _session_cache_entry(
    tmp_path_factory: pytest.TempPathFactory,
    namespace: str,
    key: str,
    names: tuple[str, ...],
    build: Callable[[Path], None],
) -> Path:
    """Build or reuse a session-local fixture directory atomically across workers."""
    from tests.fixture_cache_paths import shared_basetemp_cache

    cache_dir = shared_basetemp_cache(tmp_path_factory, namespace)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    entry = cache_dir / digest
    ready_marker = entry / ".ready"

    def _ready() -> bool:
        return ready_marker.is_file() and all((entry / name).exists() for name in names)

    if _ready():
        return entry
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if not _ready():
            if entry.exists():
                shutil.rmtree(entry)
            entry.mkdir(parents=True)
            try:
                build(entry)
                tmp_marker = entry / f".ready.{os.getpid()}.tmp"
                tmp_marker.write_bytes(b"ok\n")
                os.replace(tmp_marker, ready_marker)
            except BaseException:
                if entry.exists():
                    shutil.rmtree(entry, ignore_errors=True)
                raise
    return entry


def _write_bgzip_vcf(dest: Path, text: str) -> Path:
    from tests.vcf_pipeline_helpers import fast_bgzip_index_text

    return Path(fast_bgzip_index_text(dest, text))


@pytest.fixture
def _fast_htslib(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    from tests._vcf_cli_helpers import install_cached_build_parser
    from tests.fast_htslib_queries import install_fast_htslib_queries
    from tests.session_probe_cache import install_session_probe_cache

    install_fast_htslib_queries(monkeypatch)
    install_cached_build_parser(monkeypatch)
    install_session_probe_cache(monkeypatch, tmp_path_factory)


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    # Leave enough sites for RAW projection after dropping palindromic probes.
    def _build(root: Path) -> None:
        from tests.ancestry_helpers import build

        built = build(root, TRUTH, sites_per_contig=1100)
        meta = {
            "contigs": list(built["contigs"]),
            "length": built["length"],
            "sha256": built["sha256"],
            "sites": [list(s) for s in built["sites"]],
            "genotypes": built["genotypes"].tolist(),
            "seqs": built["seqs"],
        }
        (root / "meta.json").write_bytes(json.dumps(meta).encode("utf-8"))

    cached = _session_cache_entry(
        tmp_path_factory,
        "qc-ancestry-sample",
        json.dumps([TRUTH, 1100]),
        (
            "ref.fa",
            "ref.fa.fai",
            f"ancestry/{ancestry_reference.NAME}",
            "meta.json",
        ),
        _build,
    )
    private = tmp_path_factory.mktemp("ancestry")
    (private / "ancestry").mkdir()
    shutil.copy2(cached / "ref.fa", private / "ref.fa")
    shutil.copy2(cached / "ref.fa.fai", private / "ref.fa.fai")
    shutil.copy2(
        cached / "ancestry" / ancestry_reference.NAME,
        private / "ancestry" / ancestry_reference.NAME,
    )
    meta = json.loads((cached / "meta.json").read_text(encoding="utf-8"))
    return {
        "fasta": private / "ref.fa",
        "seqs": meta["seqs"],
        "contigs": tuple(meta["contigs"]),
        "length": meta["length"],
        "reflib": private,
        "sha256": meta["sha256"],
        "sites": [tuple(s) for s in meta["sites"]],
        "genotypes": np.array(meta["genotypes"], dtype=np.int64),
    }


@pytest.fixture(autouse=True)
def pinned(sample, monkeypatch):
    # The test reference stands in for the published one.
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])


@pytest.fixture(scope="module", autouse=True)
def _reuse_template_ids(packaged_templates: Context) -> Iterator[None]:
    """Reuse packaged microarray template IDs from the cross-worker disk cache."""
    cache_map = packaged_templates.get(revisions._TEMPLATE_ID_CACHE)
    assert cache_map is not None
    token = revisions._TEMPLATE_ID_CACHE.set(cache_map)
    try:
        yield
    finally:
        revisions._TEMPLATE_ID_CACHE.reset(token)


@pytest.fixture(scope="module")
def deep_reads(sample, tmp_path_factory: pytest.TempPathFactory) -> Path:
    def _build(root: Path) -> None:
        from tests.ancestry_helpers import reads_bam

        reads_bam(sample, root / "deep.bam", depth=10)

    cached = _session_cache_entry(
        tmp_path_factory,
        "qc-ancestry-deep-bam",
        sample["sha256"],
        ("deep.bam", "deep.bam.bai"),
        _build,
    )
    return cached / "deep.bam"


@pytest.fixture(scope="module")
def shallow_reads(sample, tmp_path_factory: pytest.TempPathFactory) -> Path:
    def _build(root: Path) -> None:
        from tests.ancestry_helpers import reads_bam

        reads_bam(sample, root / "shallow.bam", depth=2)

    cached = _session_cache_entry(
        tmp_path_factory,
        "qc-ancestry-shallow-bam",
        sample["sha256"],
        ("shallow.bam", "shallow.bam.bai"),
        _build,
    )
    return cached / "shallow.bam"


@pytest.fixture(scope="module")
def all_sites_vcf(sample, tmp_path_factory: pytest.TempPathFactory) -> Path:
    def _build(root: Path) -> None:
        lines = [
            "##fileformat=VCFv4.2",
            *(
                f"##contig=<ID={c},length={sample['length']}>"
                for c in sample["contigs"]
            ),
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS",
        ]
        for (c, pos, ref, alt), g in zip(
            sample["sites"], sample["genotypes"], strict=True
        ):
            gt = ("0/0", "0/1", "1/1")[g]
            lines.append(
                f"{sample['contigs'][c - 1]}\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT\t{gt}"
            )
        _write_bgzip_vcf(root / "s.vcf.gz", "\n".join(lines) + "\n")

    cached = _session_cache_entry(
        tmp_path_factory,
        "qc-ancestry-all-sites-vcf",
        sample["sha256"],
        ("s.vcf.gz", "s.vcf.gz.tbi"),
        _build,
    )
    return cached / "s.vcf.gz"


@pytest.fixture(scope="module")
def raw_kit(sample, tmp_path_factory: pytest.TempPathFactory) -> Path:
    def _build(root: Path) -> None:
        from tests.ancestry_helpers import raw_23andme

        kit = raw_23andme(sample, root / "kit.txt")
        kit.write_bytes(kit.read_bytes().replace(b"\r\n", b"\n"))

    cached = _session_cache_entry(
        tmp_path_factory,
        "qc-ancestry-raw-kit",
        sample["sha256"],
        ("kit.txt",),
        _build,
    )
    return cached / "kit.txt"


@pytest.fixture(scope="module")
def _ftdna_v2_inputs(
    sample: dict[str, Any], tmp_path_factory: pytest.TempPathFactory
) -> dict[bool, tuple[Path, Path, str]]:
    """Build unquoted FTDNA_V2 raw exports and modified panels once across workers."""

    def _build(root: Path) -> None:
        from wgsextract_cli.core.microarray.templates import _PACKAGED_TEMPLATES

        template = _PACKAGED_TEMPLATES / "body" / "FTDNA_V2.csv.gz"
        lines = gzip.decompress(template.read_bytes()).decode("utf-8").splitlines()
        with np.load(ancestry_reference.path(str(sample["reflib"]))) as original:
            base_arrays = dict(original)

        meta: dict[str, str] = {}
        for shifted in (False, True):
            tag = "shifted" if shifted else "exact"
            header_prefix = (
                "" if shifted else "# genome build 38\n"
            ) + "RSID,CHROMOSOME,POSITION,RESULT\n"
            if not shifted:
                body_text = (
                    ",--\n".join(line.replace("\t", ",") for line in lines) + ",--\n"
                ).replace("rs2754471,1,242453226,--", "rs2754471,1,242453226,AA")
            else:
                rows_out = []
                for line in lines:
                    rsid, chrom, pos = line.split("\t")
                    gt = "TT" if rsid == "rs2754471" else "--"
                    rows_out.append(f"{rsid},{chrom},{int(pos) + 1},{gt}\n")
                body_text = "".join(rows_out)
            (root / f"{tag}.csv").write_bytes(
                (header_prefix + body_text).encode("utf-8")
            )

            arrays = {k: v.copy() for k, v in base_arrays.items()}
            arrays["pos_GRCh38"][:] = 0
            target_build = "GRCh38" if shifted else "GRCh37"
            arrays[f"chrom_{target_build}"][0] = 1
            arrays[f"pos_{target_build}"][0] = 242453226 + shifted
            arrays["ref"][0], arrays["alt"][0] = b"C", b"T"
            panel_path = root / f"{tag}.npz"
            np.savez(panel_path, **arrays)
            meta[tag] = hashlib.sha256(panel_path.read_bytes()).hexdigest()
        (root / "meta.json").write_bytes(json.dumps(meta).encode("utf-8"))

    cached = _session_cache_entry(
        tmp_path_factory,
        "qc-ancestry-ftdna-v2",
        f"unquoted-v1:{sample['sha256']}",
        ("exact.csv", "exact.npz", "shifted.csv", "shifted.npz", "meta.json"),
        _build,
    )
    meta = json.loads((cached / "meta.json").read_text(encoding="utf-8"))
    return {
        False: (cached / "exact.csv", cached / "exact.npz", meta["exact"]),
        True: (cached / "shifted.csv", cached / "shifted.npz", meta["shifted"]),
    }


@pytest.fixture(scope="module")
def _read_error_base() -> tuple[
    np.ndarray, np.ndarray, np.ndarray, np.ndarray, dict[str, Any]
]:
    """Shared deterministic base arrays for ``test_2257`` error-rate cases."""
    rng = np.random.default_rng(2257)
    shared = rng.beta(0.4, 1.6, size=60_000)
    p = np.stack(
        [rng.beta(shared * s + 0.01, (1 - shared) * s + 0.01) for s in (6, 20, 8)],
        axis=1,
    )
    q = np.array([0.8, 0.2, 0.0])
    g = rng.binomial(2, p @ q)
    depth = rng.poisson(2, g.size)
    return p, q, g, depth, rng.bit_generator.state


@pytest.fixture(scope="module")
def _deep_ancestry_cache() -> dict[str, tuple[Path, Path, CommandResult, Path]]:
    return {}


@pytest.fixture
def deep_ancestry(
    sample: dict[str, Any],
    deep_reads: Path,
    tmp_path_factory: pytest.TempPathFactory,
    _deep_ancestry_cache: dict[str, tuple[Path, Path, CommandResult, Path]],
) -> tuple[Path, Path, CommandResult, Path]:
    """Run deep BAM ancestry once per module, inside an isolated test config."""
    cached = _deep_ancestry_cache.get("run")
    if cached is None:
        folder = _genome(tmp_path_factory.mktemp("deep-ancestry"))
        bam = _copy_bam(deep_reads, folder / "s.bam")
        result = _run(sample, bam)
        cached = (folder, bam, result, folder / "WGSEv6" / "s.ancestry.tsv")
        _deep_ancestry_cache["run"] = cached
    return cached


def _copy_bam(source: Path, dest: Path) -> Path:
    shutil.copy2(source, dest)
    shutil.copy2(f"{source}.bai", f"{dest}.bai")
    return dest


def _genome(tmp_path: Path) -> Path:
    folder = tmp_path / "genome"
    folder.mkdir()
    (folder / "genome-config.toml").write_bytes(b"")
    return folder


def _run(fixture: dict, input: Path, **kwargs):
    params = api.AncestryAdmixtureParams(
        input=input,
        ref=kwargs.pop("ref", fixture["fasta"]),
        build=kwargs.pop("build", "hg38"),
        bootstrap=kwargs.pop("bootstrap", 30),
        threads=2,
        **kwargs,
    )
    return api.ancestry.admixture(params, check=False)


def _k7(table: Path) -> dict[str, tuple[float, float, float]]:
    with table.open(encoding="utf-8") as f:
        return {
            row["component"]: (
                float(row["proportion"]),
                float(row["lower_95"]),
                float(row["upper_95"]),
            )
            for row in csv.DictReader(f, delimiter="\t")
            if row["k"] == "7"
        }


def _close_to_truth(k7: dict[str, tuple[float, float, float]], tolerance: float):
    for j, truth in enumerate(TRUTH):
        value, _low, _high = k7[f"Component {j + 1} of 7"]
        assert abs(value - truth) <= tolerance, (j, value, truth)


def test_projection_recovers_known_proportions_from_calls():
    rng = np.random.default_rng(1)
    p = rng.beta(0.5, 0.5, size=(20_000, 4))
    q = np.array([0.5, 0.25, 0.25, 0.0])
    g = rng.binomial(2, p @ q)
    result = ancestry.project(p, ancestry.hard_call_likelihoods(g), bootstrap=20)
    assert np.abs(result.proportions - q).max() < 0.02
    assert result.proportions.sum() == pytest.approx(1.0)
    assert (result.lower <= q + 0.02).all() and (q - 0.02 <= result.upper).all()


@pytest.mark.parametrize("error", [0.0005, 0.005])
def test_2257_read_error_is_fitted_so_low_depth_does_not_shift_shares(
    _read_error_base, error
):
    # Mostly rare alt alleles, as in the panel, and two related components.
    p, q, g, depth, rng_state = _read_error_base
    rng = np.random.default_rng()
    rng.bit_generator.state = rng_state
    alt = rng.binomial(depth, np.array([error, 0.5, 1 - error])[g])
    read = depth > 0
    ref, alt, p = (depth - alt)[read], alt[read], p[read]

    fitted = ancestry.fit_read_error(p, ref, alt)

    assert error / 1.5 < fitted < error * 1.5
    likelihoods = ancestry.genotype_likelihoods(ref, alt, fitted)
    shares = ancestry.project(p, likelihoods, bootstrap=0).proportions
    assert np.abs(shares - q).max() < 0.015


@pytest.mark.parametrize(
    ("panel_depth", "expected"), [(None, "high"), (2.0, "high"), (0.6, "medium")]
)
def test_2257_confidence_falls_with_panel_wide_depth(panel_depth, expected):
    assert _confidence(150_000, 0.05, panel_depth) == expected


@needs_htslib
def test_bam_reads_give_the_proportions_and_record_a_fact(sample, deep_ancestry):
    folder, bam, result, table = deep_ancestry
    assert result.exit_code == 0, result.error
    k7 = _k7(table)
    _close_to_truth(k7, 0.05)
    value, low, high = k7["Component 1 of 7"]
    assert low <= TRUTH[0] <= high
    manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    assert manifest["metrics"]["ancestry_sites"] == len(sample["sites"])
    assert manifest["metrics"]["ancestry_k7_component_1_of_7"] == pytest.approx(
        value, abs=1e-4
    )
    assert manifest["metrics"]["ancestry_depth"] == pytest.approx(10, abs=0.5)
    assert manifest["metrics"]["ancestry_panel_depth"] == pytest.approx(10, abs=0.5)
    # The fixture's reads have no errors.
    assert manifest["metrics"]["ancestry_read_error"] < 0.001
    fact = sample_workspace.SampleWorkspace(folder).fact("ancestry", bam)
    assert fact is not None
    assert fact.value["Component 1 of 7"] == pytest.approx(value, abs=0.001)
    # Too few sites for a precise estimate: reported, with a warning.
    assert "ancestry_few_sites" in {w.code for w in result.warnings}

    # The personal report shows both views, worded as reference proportions.
    import jsonschema

    report = api.report.make(api.ReportMakeParams(workspace=folder))
    section = report.details["sections"]["ancestry"]
    jsonschema.validate(report.details, personal_report.load_schema())
    shown = {(c["k"], c["name"]): c["proportion"] for c in section["components"]}
    assert shown[7, "Component 1 of 7"] == pytest.approx(value, abs=1e-4)
    assert {k for k, _ in shown} == {7, 12}
    html = next(folder.glob("*_personal_report.html")).read_text(encoding="utf-8")
    assert "not ethnicities" in html and "Component 1 of 7" in html


@needs_htslib
@pytest.mark.parametrize("query_fails", [False, True])
def test_1247_ancestry_finishes_when_tools_fill_stderr(
    tmp_path, sample, shallow_reads, monkeypatch, query_fails
):
    require_bare_name_fakes()
    bcftools = shutil.which("bcftools")
    assert bcftools is not None
    bam = _copy_bam(shallow_reads, tmp_path / "noisy.bam")
    bindir = tmp_path / "bin"
    python_tool(
        bindir,
        "bcftools",
        "import os, signal, sys\n"
        "if sys.argv[1:2] == ['mpileup']:\n"
        "    signal.alarm(15)\n"
        "    sys.stderr.write('mpileup warning\\n' * 32768)\n"
        "    sys.stderr.flush()\n"
        "    signal.alarm(0)\n"
        f"if {query_fails!r} and sys.argv[1:2] == ['query']:\n"
        "    signal.alarm(15)\n"
        "    sys.stderr.write('query warning\\n' * 32768 + 'query diagnostic\\n')\n"
        "    sys.exit(1)\n"
        f"os.execv({bcftools!r}, [{bcftools!r}, *sys.argv[1:]])\n",
    )
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])

    result = _run(sample, bam, bootstrap=0)

    if query_fails:
        assert result.exit_code == 1
        assert "query diagnostic" in str(result.error)
    else:
        assert result.exit_code == 0, result.error
        assert result.metrics["ancestry_sites"] == len(sample["sites"])


@needs_htslib
def test_low_coverage_widens_the_intervals_without_bias(
    tmp_path, sample, deep_ancestry, shallow_reads
):
    _, _, deep, deep_table = deep_ancestry
    bam = _copy_bam(shallow_reads, tmp_path / "shallow.bam")
    shallow = _run(sample, bam)
    k_deep = _k7(deep_table)
    k_shallow = _k7(tmp_path / "WGSEv6" / "shallow.ancestry.tsv")
    assert deep.exit_code == shallow.exit_code == 0
    _close_to_truth(k_shallow, 0.1)
    name = "Component 1 of 7"
    assert (k_shallow[name][2] - k_shallow[name][1]) > (
        k_deep[name][2] - k_deep[name][1]
    )
    assert k_shallow[name][1] <= TRUTH[0] <= k_shallow[name][2]


@needs_htslib
def test_all_sites_vcf_and_microarray_file(tmp_path, sample, all_sites_vcf, raw_kit):
    vcf = tmp_path / "s.vcf.gz"
    shutil.copy2(all_sites_vcf, vcf)
    shutil.copy2(f"{all_sites_vcf}.tbi", f"{vcf}.tbi")
    result = _run(sample, vcf, bootstrap=4)
    assert result.exit_code == 0, result.error
    _close_to_truth(_k7(tmp_path / "WGSEv6" / "s.ancestry.tsv"), 0.05)
    # #617: the PCA projection polygenic scores use, from every site.
    assert result.metrics["ancestry_pca_sites_fraction"] == 1.0
    assert "ancestry_pc1" in result.metrics
    # The GUI's Ancestral Roots shows the result card: a bar per component.
    card = render_card(result)
    # Named as the app names the task, with the CLI command in the footer.
    assert "<h1>Ancestral Roots</h1>" in card
    assert "<title>Ancestral Roots · WGS Extract</title>" in card
    assert "<code>wgsextract ancestry admixture</code>" in card
    assert "<h1><code>ancestry admixture</code></h1>" not in card
    assert "<h2>About these numbers</h2>" in card
    assert "<h2>K=7 (continental)</h2>" in card
    assert "<h2>K=12 (sub-continental)</h2>" in card
    assert card.count("background:var(--accent)") >= 2
    assert "95% interval" in card

    raw = tmp_path / "kit.txt"
    shutil.copy2(raw_kit, raw)
    # The build of a microarray file is found from its positions.
    result = _run(sample, raw, build=None, ref=sample["reflib"], bootstrap=0)
    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_build"] == "hg38"
    _close_to_truth(_k7(tmp_path / "WGSEv6" / "kit.ancestry.tsv"), 0.05)


@needs_htslib
def test_2066_saved_ancestry_does_not_follow_shared_vcf_between_people(
    tmp_path: Path, sample: dict[str, Any], all_sites_vcf: Path
) -> None:
    data = tmp_path / "data"
    people = data / "mygenomes"
    alice = people / "Alice"
    bob = people / "Bob"
    alice.mkdir(parents=True)
    bob.mkdir()
    single = bob / "bob.vcf.gz"
    shutil.copy2(all_sites_vcf, single)
    shutil.copy2(f"{all_sites_vcf}.tbi", f"{single}.tbi")
    shared_lines: list[str] = []
    with gzip.open(single, "rt", encoding="utf-8") as lines:
        for line in lines:
            if line.startswith("#CHROM"):
                shared_lines.append(
                    line.rstrip().removesuffix("\tS") + "\tAlice\tBob\n"
                )
            elif line.startswith("#"):
                shared_lines.append(line)
            else:
                shared_lines.append(line.rstrip() + "\t0/0\n")
    shared = _write_bgzip_vcf(alice / "shared.vcf.gz", "".join(shared_lines))

    saved = tmp_path / "state" / "jobs"
    saved.mkdir(parents=True)
    cases = [
        ("alice-selected", shared, "Alice", True),
        ("bob-multisample", shared, "Bob", False),
        ("bob-single", single, None, False),
    ]
    for job_id, source, who, explicit in cases:
        result = _run(sample, source, sample=who, bootstrap=0, outdir=data / job_id)
        assert result.exit_code == 0, result.error
        assert result.metrics["vcf_multisample"] is (source == shared)
        if explicit:
            # A saved job without the newer metric still declares its sample.
            result.metrics.pop("vcf_multisample")
        params = {"input": str(source), **({"sample": who} if explicit else {})}
        job = Job(
            job_id,
            "ancestry/admixture",
            "job",
            params,
            status="succeeded",
            result=result.to_dict(),
        )
        save_record(saved, job.record())

    report = data / "legacy-mt.tsv"
    report.write_bytes(b"Sample\tHaplogroup\nAlice\tH1\nBob\tJ1\n")
    legacy = Job(
        "legacy-mt",
        "lineage/mt",
        "job",
        {"input": str(shared)},
        status="succeeded",
        result=CommandResult(
            command="lineage mt",
            inputs=[FileRecord.describe(shared, "input")],
            outputs=[FileRecord.describe(report, "haplogroup_report")],
            metrics={"haplogroup": "H1"},
        ).to_dict(),
    )
    save_record(saved, legacy.record())

    def route(path: Path) -> str:
        return f"/jobs?{urlencode({'source': str(path)})}"

    with _serve(tmp_path, [data], browse_roots=[people]) as client:
        _, library = client.request("GET", "/library")
        by_name = {person["name"]: person for person in library["people"]}
        assert {file["name"] for file in by_name["Alice"]["files"]} == {shared.name}
        assert client.request("GET", route(shared)) == (200, {"jobs": []})
        _, listing = client.request("GET", "/browse")
        root = listing["entries"][0]["root"]
        _, listing = client.request(
            "GET", f"/browse?{urlencode({'root': root, 'path': 'Alice'})}"
        )
        choice = next(
            file for file in listing["entries"] if file["name"] == shared.name
        )
        status, _ = client.request(
            "POST",
            "/library/register",
            {
                "root": root,
                "path": choice["path"],
                "file_version": choice["file_version"],
                "version": library["version"],
                "person_id": by_name["Bob"]["id"],
            },
        )
        assert status == 200
        _, reassigned = client.request("GET", "/library")
        bob_files = next(
            person["files"]
            for person in reassigned["people"]
            if person["name"] == "Bob"
        )
        assert {file["name"] for file in bob_files} == {shared.name, single.name}
        assert client.request("GET", route(shared)) == (200, {"jobs": []})
        _, historical = client.request("GET", f"/jobs/{legacy.id}")
        assert historical["result"]["metrics"]["haplogroup"] == "H1"
        _, valid = client.request("GET", route(single))
        assert [job["id"] for job in valid["jobs"]] == ["bob-single"]
        _, saved_result = client.request("GET", "/jobs/bob-single")
        populations = saved_result["result"]["details"]["reference_populations"]
        assert populations["ancestry_k7_component_1_of_7"] == ["Yoruba"]
        assert populations["ancestry_k12_component_12_of_12"] == ["Yoruba"]


@needs_htslib
def test_1992_guided_ancestry_job_exposes_an_unusable_local_panel(
    tmp_path: Path, sample: dict[str, Any], raw_kit: Path
) -> None:
    raw = tmp_path / "kit.txt"
    shutil.copy2(raw_kit, raw)
    with _serve(tmp_path, [tmp_path, sample["reflib"]]) as client:
        status, queued = client.request(
            "POST",
            "/ops/ancestry/admixture",
            {
                "input": str(raw),
                "ref": str(sample["fasta"]),
                "outdir": str(tmp_path),
                "download": False,
            },
        )
        assert status == 202, queued
        status, job = client.request("GET", f"/jobs/{queued['id']}?wait=30")
    assert status == 200 and job["status"] == "failed", job
    assert "pinned SHA-256" in job["result"]["error"]["message"]
    assert not list(tmp_path.glob("*.ancestry.tsv"))


@needs_htslib
def test_1903_raw_ancestry_uses_declared_build(tmp_path, sample, raw_kit):
    raw = tmp_path / "kit.txt"
    raw.write_bytes(b"# reference genome build 36\n" + raw_kit.read_bytes())

    result = _run(sample, raw, build=None, bootstrap=0)

    assert result.exit_code == 1
    assert "NCBI36" in result.error.message
    assert "microarray liftover" in result.error.message

    corrected = _run(sample, raw, build="hg38", bootstrap=0)

    assert corrected.exit_code == 0, corrected.error
    assert corrected.metrics["ancestry_build"] == "hg38"
    assert "ancestry_raw_build_mismatch" in {w.code for w in corrected.warnings}


@needs_htslib
def test_1903_raw_ancestry_facts_from_before_the_fix_are_not_reused(
    tmp_path, sample, raw_kit
):
    import tomli_w

    folder = _genome(tmp_path)
    raw = folder / "kit.txt"
    shutil.copy2(raw_kit, raw)
    assert _run(sample, raw, build=None, bootstrap=0).exit_code == 0
    workspace = sample_workspace.SampleWorkspace(folder)
    assert workspace.detected("ancestry", raw) is not None

    toml = folder / sample_workspace.WORKSPACE_FILE
    document = read_toml(toml)
    document["detected"][workspace.key(raw)]["ancestry"]["version"] = 1
    toml.write_bytes(tomli_w.dumps(document).encode("utf-8"))

    assert workspace.detected("ancestry", raw) is None


@needs_htslib
def test_1903_raw_ancestry_masks_all_palindromic_sites_and_n(tmp_path, sample):
    raw = tmp_path / "kit.txt"
    lines = ["# This data file generated by 23andMe", "# genome build 38"]
    expected_sites = 0
    for i, ((chrom, pos, ref, alt), dosage) in enumerate(
        zip(sample["sites"], sample["genotypes"], strict=True)
    ):
        gt = (ref * 2, ref + alt, alt * 2)[dosage]
        if i < 2:
            gt = ("NN", ref + "N")[i]
        elif {ref, alt} not in ({"A", "T"}, {"C", "G"}):
            expected_sites += 1
        lines.append(f"rs{i}\t{chrom}\t{pos}\t{gt}")
    raw.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))

    result = _run(sample, raw, build=None, bootstrap=0)

    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_sites"] == expected_sites
    assert "ancestry_raw_strand_ambiguous" in {w.code for w in result.warnings}


@needs_htslib
@pytest.mark.parametrize("shifted", [False, True], ids=["exact", "marker-only"])
def test_1903_raw_ancestry_matches_chip_coordinates_not_just_marker_ids(
    tmp_path, sample, monkeypatch, _ftdna_v2_inputs, shifted
):
    # Real template coordinates identify the revision without relying on a
    # guessed chip label or mocking the strand-quirk lookup.
    # FTDNA_V2 is a packaged GRCh37 template whose vendor reported rs2754471
    # on the reverse strand (strand.tsv).
    cached_csv, cached_panel, panel_sha256 = _ftdna_v2_inputs[shifted]
    raw = tmp_path / "v2.csv"
    shutil.copy2(cached_csv, raw)

    library = tmp_path / "reference"
    panel = ancestry_reference.path(str(library))
    panel.parent.mkdir(parents=True)
    shutil.copy2(cached_panel, panel)
    monkeypatch.setattr(ancestry_reference, "SHA256", panel_sha256)

    result = _run(sample, raw, ref=library, build=None, bootstrap=0)

    assert result.exit_code == 1
    assert "Only 1 of the 1 ancestry sites" in result.error.message
    assert ("ancestry_raw_build_mismatch" in {w.code for w in result.warnings}) == (
        not shifted
    )


@needs_htslib
def test_partial_variants_only_vcf_is_refused(tmp_path, sample):
    """A variants-only VCF of part of the genome: its missing sites can't be
    told hom-ref, and its variants alone would bias the proportions."""
    lines = [
        "##fileformat=VCFv4.2",
        *(f"##contig=<ID={c},length={sample['length']}>" for c in sample["contigs"]),
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS",
    ]
    for (c, pos, ref, alt), g in zip(sample["sites"], sample["genotypes"], strict=True):
        if g == 0:
            continue
        gt = ("0/0", "0/1", "1/1")[g]
        lines.append(
            f"{sample['contigs'][c - 1]}\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT\t{gt}"
        )
    vcf = _write_bgzip_vcf(tmp_path / "v.vcf.gz", "\n".join(lines) + "\n")
    result = _run(sample, vcf)
    assert result.exit_code == 1
    assert "lists only variants" in result.error.message
    assert not (tmp_path / "v.ancestry.tsv").exists()
    assert not (tmp_path / "WGSEv6" / "v.ancestry.tsv").exists()


@needs_htslib
def test_too_few_sites_are_refused(tmp_path, sample):
    from tests.ancestry_helpers import reads_bam

    bam = reads_bam(sample, tmp_path / "few.bam", depth=2, sites=1500)
    result = _run(sample, bam)
    assert result.exit_code == 1
    assert "1,500" in result.error.message
    assert not (tmp_path / "few.ancestry.tsv").exists()
    assert not (tmp_path / "WGSEv6" / "few.ancestry.tsv").exists()


@needs_htslib
def test_reference_not_matching_its_pin_is_refused(
    tmp_path, sample, shallow_reads, monkeypatch
):
    monkeypatch.setattr(ancestry_reference, "SHA256", "0" * 64)
    bam = _copy_bam(shallow_reads, tmp_path / "s.bam")
    result = _run(sample, bam)
    assert result.exit_code == 1
    assert "SHA-256" in result.error.message


@needs_htslib
@pytest.mark.parametrize("consent", ["flag", "config"])
def test_1052_reference_download_needs_consent_then_cached_runs_stay_offline(
    tmp_path, sample, monkeypatch, raw_kit, consent
):
    library = tmp_path / "library"
    published = sample["reflib"] / "ancestry" / ancestry_reference.NAME
    fetched = []

    def download(url, dest, *_args, expected_sha256=None, **_kwargs):
        # The network boundary: GitHub serves the published file.
        fetched.append(url)
        if url == ancestry_reference.REGIONS_URL:
            return False  # the optional regional view; see test_ancestry_regions.py
        assert expected_sha256 == sample["sha256"]
        Path(dest).write_bytes(published.read_bytes())
        return True

    monkeypatch.setattr(ancestry_reference, "download_file", download)
    raw = tmp_path / "kit.txt"
    shutil.copy2(raw_kit, raw)
    refused = _run(sample, raw, build=None, ref=library)
    assert refused.exit_code == 3
    assert refused.error and "--download" in refused.error.message
    assert not fetched
    from wgsextract_cli.core.config import settings

    monkeypatch.setitem(settings, "allow_reference_downloads", consent == "config")
    result = _run(
        sample,
        raw,
        build=None,
        ref=library,
        bootstrap=0,
        download=True if consent == "flag" else None,
    )
    assert result.exit_code == 0, result.error
    assert fetched == [ancestry_reference.URL, ancestry_reference.REGIONS_URL]
    assert (library / "ancestry" / ancestry_reference.NAME).is_file()

    # Installed: no second download.
    monkeypatch.setitem(settings, "allow_reference_downloads", False)
    assert _run(sample, raw, build=None, ref=library, bootstrap=0).exit_code == 0
    assert len(fetched) == 2

    deleted = api.data.remove(api.DataRemoveParams(dataset="ancestry", ref=library))
    assert deleted.exit_code == 0
    assert not (library / "ancestry").exists()


@needs_htslib
def test_863_partial_variants_only_vcf_uses_its_gvcf_for_reference_sites(
    tmp_path, sample
):
    """Issue #863: a variants-only VCF of part of the genome was refused, since
    a site it lacks may be hom-ref or never looked at. With the gVCF its
    caller published beside it, a missing site is hom-ref only where the gVCF
    calls it callable reference; the sites no read covered stay missing."""
    from tests.ancestry_helpers import reads_bam

    covered = 2400
    bam = reads_bam(sample, tmp_path / "s.bam", depth=20, sites=covered)
    called = api.call.small(
        api.CallSmallParams(
            input=bam,
            ref=sample["fasta"],
            outdir=tmp_path / "calls",
            threads=min(3, os.cpu_count() or 2),
            ploidy="GRCh38",
            reference_evidence="gvcf",
        )
    )
    assert called.status == "ok", called.error
    vcf = tmp_path / "calls" / "s_snp.vcf.gz"
    result = _run(sample, vcf, bootstrap=0)
    assert result.exit_code == 0, result.error
    # The 2,400 covered sites: their variants called, the rest from the gVCF.
    assert result.metrics["ancestry_sites"] == covered
    hom_ref = int((sample["genotypes"][:covered] == 0).sum())
    assert result.metrics["ancestry_missing_sites_callable_reference"] == hom_ref
    assert (
        result.metrics["ancestry_missing_sites_uncovered"]
        == len(sample["sites"]) - covered
    )
    table = next(o.path for o in result.outputs if o.role == "ancestry_table")
    _close_to_truth(_k7(Path(table)), 0.1)

    # Without the gVCF the same VCF is refused, as before.
    for name in ("s_snp.indel.g.vcf.gz", "s_snp.indel.g.vcf.gz.tbi"):
        (tmp_path / "calls" / name).unlink()
    assert _run(sample, vcf).exit_code == 1


@needs_htslib
def test_2639_admixture_rejects_multisample_alignment(tmp_path, sample):
    """#2639: multi-SM BAM/CRAMs would concatenate per-sample AD columns in
    bcftools query; ancestry admixture must refuse them cleanly."""
    from tests.htslib_helpers import sam_to_bam
    from wgsextract_cli.commands.ancestry import admixture
    from wgsextract_cli.core import ancestry_reference
    from wgsextract_cli.core.utils import WGSExtractError

    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:10000",
        "@RG\tID:rg1\tSM:SAMPLE_A",
        "@RG\tID:rg2\tSM:SAMPLE_B",
        f"r1\t0\tchr1\t10\t60\t20M\t*\t0\t0\t{'A' * 20}\t{'I' * 20}\tRG:Z:rg1",
        f"r2\t0\tchr1\t10\t60\t20M\t*\t0\t0\t{'A' * 20}\t{'I' * 20}\tRG:Z:rg2",
    ]
    bam = Path(sam_to_bam(lines, tmp_path / "multi.bam"))
    ref = ancestry_reference.load(str(sample["reflib"]))
    params = api.AncestryAdmixtureParams(
        input=bam, ref=sample["fasta"], outdir=tmp_path / "out", build="hg38"
    )
    with pytest.raises(
        WGSExtractError, match="single-sample alignment.*SAMPLE_A.*SAMPLE_B"
    ):
        admixture._alignment_genotypes(params, ref, tmp_path)
    result = _run(sample, bam, build="hg38")
    assert result.exit_code == 1
    assert result.error and "single-sample alignment" in result.error.message
