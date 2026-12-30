"""`ancestry admixture --paint`: chromosome painting (local ancestry) without
phasing, read from a consensus FASTA, a VCF or a microarray file (#2353)."""

from __future__ import annotations

import csv
import functools
import json
import shutil
import subprocess
from contextvars import Context
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from tests.ancestry_helpers import (
    build,
    painting_file,
    raw_23andme,
    reads_bam,
    regions_file,
)
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib
from tests.microarray_template_cache import (
    packaged_templates as packaged_templates,
)
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import fast_bgzip_index_text
from wgsextract_cli import api
from wgsextract_cli.commands.ancestry import _cfasta, _painting, admixture
from wgsextract_cli.core import ancestry, ancestry_reference, painting
from wgsextract_cli.core.raw.consensus_codes import encode_consensus_pair
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.result_card import render_card

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

TRUTH = [0.5, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0]


def _tracts(rng, chrom, pos, q, generations):
    """One chromosome copy's true component at each site, switching as the
    model does."""
    out = np.empty(len(pos), dtype=np.int64)
    switch = np.ones(len(pos))
    for c in np.unique(chrom):
        rows = np.flatnonzero(chrom == c)
        switch[rows] = painting._switch(pos[rows], generations, painting.CM_PER_MB)
        switch[rows[0]] = 1.0
    current = 0
    for i in range(len(pos)):
        if rng.random() < switch[i]:
            current = rng.choice(len(q), p=q)
        out[i] = current
    return out


@functools.lru_cache(maxsize=8)
def _admixed(seed=3, sites=6000, k=3, chromosomes=2, generations=6.0):
    """Sites 20 kb apart on ``chromosomes`` autosomes, well-separated
    component frequencies, and a 50/50 admixed person of components 0 and 1."""
    rng = np.random.default_rng(seed)
    per = sites // chromosomes
    chrom = np.repeat(np.arange(1, chromosomes + 1), per)
    pos = np.tile(np.arange(1, per + 1) * 20_000, chromosomes)
    p = rng.beta(0.3, 0.3, size=(len(pos), k))
    q = np.array([0.5, 0.5] + [0.0] * (k - 2))
    a = _tracts(rng, chrom, pos, q, generations)
    b = _tracts(rng, chrom, pos, q, generations)
    rows = np.arange(len(pos))
    g = (rng.random(len(pos)) < p[rows, a]).astype(int) + (
        rng.random(len(pos)) < p[rows, b]
    ).astype(int)
    truth = np.sort(np.stack([a, b], axis=1), axis=1)
    for arr in (p, chrom, pos, g, truth):
        arr.flags.writeable = False
    return p, chrom, pos, g, truth


def _called(result, chrom, pos):
    called = np.full((len(pos), 2), -1)
    for s in result.segments:
        sel = (chrom == s.chrom) & (pos >= s.start) & (pos <= s.end)
        called[sel] = sorted((s.first, s.second))
    return called


def test_painting_recovers_known_tracts_from_unphased_calls():
    p, chrom, pos, g, truth = _admixed()
    likelihoods = ancestry.hard_call_likelihoods(g)
    global_fit = ancestry.project(p, likelihoods, bootstrap=0)
    result = painting.paint(p, likelihoods, chrom, pos, global_fit.proportions)
    called = _called(result, chrom, pos)
    assert (called >= 0).all(), "every site belongs to one segment"
    assert (called == truth).all(axis=1).mean() > 0.95
    assert set(result.components) == {0, 1}, (
        "a component ruled out globally is no state"
    )
    assert result.shares.sum() == pytest.approx(1.0)
    assert result.shares[0] == pytest.approx((truth == 0).mean(), abs=0.05)
    assert result.generations in painting.GENERATIONS
    assert 0.9 < result.mean_posterior <= 1.0


def test_painting_from_genotype_likelihoods_matches_hard_calls():
    p, chrom, pos, g, truth = _admixed(seed=5)
    rng = np.random.default_rng(1)
    alt = rng.binomial(20, g / 2)
    likelihoods = ancestry.genotype_likelihoods(20 - alt, alt, 0.01)
    q = np.array([0.5, 0.5, 0.0])
    result = painting.paint(p, likelihoods, chrom, pos, q)
    assert (_called(result, chrom, pos) == truth).all(axis=1).mean() > 0.95


def test_one_component_paints_everything_with_it():
    p, chrom, pos, g, _ = _admixed()
    result = painting.paint(
        p, ancestry.hard_call_likelihoods(g), chrom, pos, np.array([0.0, 1.0, 0.0])
    )
    assert [(s.first, s.second) for s in result.segments] == [(1, 1), (1, 1)]
    assert result.shares.tolist() == [0.0, 1.0, 0.0]
    assert result.mean_posterior == pytest.approx(1.0)


def test_tempering_softens_the_posteriors_but_keeps_the_tracts():
    p, chrom, pos, g, truth = _admixed(seed=5)
    full = painting.paint(p, np.eye(3)[g], chrom, pos, np.array([0.5, 0.5, 0.0]))
    tempered = painting.paint(
        p, np.eye(3)[g], chrom, pos, np.array([0.5, 0.5, 0.0]), temper=0.3
    )
    assert tempered.mean_posterior < full.mean_posterior
    assert (_called(tempered, chrom, pos) == truth).all(axis=1).mean() > 0.9
    with pytest.raises(ValueError, match="temper"):
        painting.paint(p, np.eye(3)[g], chrom, pos, np.array([0.5, 0.5, 0.0]), temper=0)


def test_sites_out_of_genome_order_are_refused():
    p, chrom, pos, g, _ = _admixed()
    with pytest.raises(ValueError, match="genome order"):
        painting.paint(
            p,
            ancestry.hard_call_likelihoods(g),
            chrom,
            pos[::-1],
            np.array([0.5, 0.5, 0]),
        )


def test_segment_copies_keep_their_track_across_a_change():
    """(A, B) then (B, B): the B copy stays on the second track, so a
    karyogram changes colour only on the track whose ancestry changed."""
    pos = np.arange(1, 7) * 1000
    segments = painting._segments(
        1,
        pos,
        np.array([0, 0, 0, 1, 1, 1]),
        np.array([1, 1, 1, 1, 1, 1]),
        np.ones(6),
    )
    assert [(s.first, s.second) for s in segments] == [(0, 1), (1, 1)]
    segments = painting._segments(
        1,
        pos,
        np.array([0, 0, 0, 0, 0, 0]),
        np.array([1, 1, 1, 0, 0, 0]),
        np.ones(6),
        previous=(1, 0),
    )
    assert [(s.first, s.second) for s in segments] == [(1, 0), (0, 0)]


# --- The command ---------------------------------------------------------------


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    return build(tmp_path_factory.mktemp("painting"), TRUTH, sites_per_contig=1100)


# The regions' genetic regions: Region 1 (the person's first component) is
# Sub-Saharan African, Region 2 (the second) European.
CODES = ("AFR", "EUR", "MID", "CSA", "EAS", "AMR", "OCE", "CSA", "EAS", "OCE")


@pytest.fixture(scope="module")
def _prebuilt_groups(sample):
    folder = sample["reflib"] / "ancestry"
    staging = sample["reflib"].parent / "_painting_staging"
    staging.mkdir(exist_ok=True)
    regions = sample["reflib"].parent / "regions-v1.npz"
    regions_file(sample, regions, codes=CODES)
    staged_paint = staging / ancestry_reference.PAINTING_NAME
    paint_sha = painting_file(regions, staged_paint, folder / ancestry_reference.NAME)
    with np.load(folder / ancestry_reference.NAME) as data:
        total = len(data["P7"])
    staged_v2 = staging / ancestry_reference.REGIONS_NAME
    v2_sha = regions_file(sample, staged_v2, extra=5, seed=9, rows=range(0, total, 2))
    return {
        "regions": regions,
        "paint": staged_paint,
        "paint_sha": paint_sha,
        "v2": staged_v2,
        "v2_sha": v2_sha,
    }


@pytest.fixture
def groups(sample, _prebuilt_groups, monkeypatch):
    """Painting's file, installed beside the test reference: the continental
    groups of a 10-region view (``CODES``), kept outside the library, which
    painting doesn't read. A 12-region v2 view over half the sites sits beside
    it for the report."""
    install_tool_version_cache(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    folder = sample["reflib"] / "ancestry"
    dest = folder / ancestry_reference.PAINTING_NAME
    shutil.copyfile(_prebuilt_groups["paint"], dest)
    monkeypatch.setattr(
        ancestry_reference, "PAINTING_SHA256", _prebuilt_groups["paint_sha"]
    )
    v2 = folder / ancestry_reference.REGIONS_NAME
    shutil.copyfile(_prebuilt_groups["v2"], v2)
    monkeypatch.setattr(
        ancestry_reference, "REGIONS_SHA256", _prebuilt_groups["v2_sha"]
    )
    yield {"file": dest, "regions": _prebuilt_groups["regions"]}
    dest.unlink(missing_ok=True)
    v2.unlink(missing_ok=True)


@pytest.fixture(scope="module")
def person_cfasta(sample) -> Path:
    return cfasta(sample, sample["reflib"].parent / "person.cfa.gz")


@pytest.fixture(scope="module")
def deep_bam(sample) -> Path:
    return reads_bam(sample, sample["reflib"].parent / "person-60x.bam", depth=60)


@pytest.fixture(scope="module")
def shallow_bam(sample) -> Path:
    return reads_bam(sample, sample["reflib"].parent / "shallow-2x.bam", depth=2)


@pytest.fixture(scope="module")
def raw_kit(sample) -> Path:
    return raw_23andme(sample, sample["reflib"].parent / "kit-template.txt")


def _copy_bam(source: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)
    shutil.copyfile(Path(f"{source}.bai"), Path(f"{dest}.bai"))
    return dest


def _copy_cfasta(source: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", ".fai", ".gzi"):
        src = Path(f"{source}{suffix}")
        if src.is_file():
            shutil.copyfile(src, Path(f"{dest}{suffix}"))
    return dest


def cfasta(
    sample: dict,
    path: Path,
    *,
    unread: frozenset[int] = frozenset(),
    codes: dict[int, str] | None = None,
) -> Path:
    """A bgzipped, indexed .cfa of the person: the reference sequence with
    each site's genotype as its diploid code, ``N`` at site indexes ``unread``
    and the given ``codes`` at others."""
    seqs = {c: bytearray(s.encode("ascii")) for c, s in sample["seqs"].items()}
    contigs = sample["contigs"]
    for i, ((c, pos, ref, alt), g) in enumerate(
        zip(sample["sites"], sample["genotypes"], strict=True)
    ):
        alleles = (ref + ref, ref + alt, alt + alt)[g]
        code = "N" if i in unread else encode_consensus_pair(alleles[0], alleles[1])
        seqs[contigs[c - 1]][pos - 1] = ord((codes or {}).get(i, code))
    path.parent.mkdir(parents=True, exist_ok=True)
    if _pysam is not None:
        with _pysam.BGZFile(str(path), "wb1") as f:
            for contig, seq in seqs.items():
                f.write(f">{contig}\n".encode("ascii"))
                raw = bytes(seq)
                f.write(
                    b"\n".join(raw[i : i + 80] for i in range(0, len(raw), 80)) + b"\n"
                )
        _pysam.faidx(str(path))
        return path
    plain = path.with_suffix("")
    with plain.open("wb") as f:
        for contig, seq in seqs.items():
            f.write(f">{contig}\n".encode("ascii"))
            raw = bytes(seq)
            f.write(b"\n".join(raw[i : i + 80] for i in range(0, len(raw), 80)) + b"\n")
    subprocess.run(["bgzip", "-f", str(plain)], check=True)
    subprocess.run(["samtools", "faidx", str(path)], check=True)
    return path


@pytest.fixture
def run_admixture(groups, packaged_templates: Context):
    def invoke(dataset: dict, input: Path, outdir: Path, **kwargs):
        params = api.AncestryAdmixtureParams(
            input=input,
            ref=dataset["fasta"],
            build="hg38",
            bootstrap=0,
            threads=2,
            outdir=outdir,
            **kwargs,
        )
        return packaged_templates.copy().run(
            api.ancestry.admixture, params, check=False
        )

    return invoke


def _segments(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


@needs_htslib
def test_cfasta_input_is_read_like_the_vcf_calls(tmp_path, sample, groups):
    unread = frozenset(range(0, 3300, 10))
    path = cfasta(sample, tmp_path / "person.cfa.gz", unread=unread)
    reference = ancestry_reference.load(str(sample["reflib"]))
    genotypes = _cfasta.cfasta_genotypes(str(path), reference, tmp_path, build="hg38")
    sites = reference.sites("hg38")
    expected = [i for i in range(len(sites.pos)) if i not in unread]
    assert genotypes.rows.tolist() == sites.index[expected].tolist()
    assert genotypes.likelihoods.argmax(axis=1).tolist() == [
        int(sample["genotypes"][i]) for i in expected
    ]


@needs_htslib
def test_cfasta_deletions_are_unread_and_insertion_flags_are_read(
    tmp_path, sample, groups
):
    """A deletion (``-``) or het deletion (B, D, H, V) is no call; a lowercase
    base only flags an insertion after the site, whose own call stands."""
    reference = ancestry_reference.load(str(sample["reflib"]))
    sites = reference.sites("hg38")
    deleted = {0: "-", 1: "B", 2: "D", 3: "H", 4: "V"}
    flagged = {}
    for i in range(5, 9):
        ref, alt = sample["sites"][i][2:]
        alleles = (ref + ref, ref + alt, alt + alt)[int(sample["genotypes"][i])]
        flagged[i] = encode_consensus_pair(alleles[0], alleles[1]).lower()
    path = cfasta(sample, tmp_path / "person.cfa.gz", codes={**deleted, **flagged})
    genotypes = _cfasta.cfasta_genotypes(str(path), reference, tmp_path, build="hg38")
    read = set(genotypes.rows.tolist())
    assert not read & set(sites.index[list(deleted)].tolist())
    assert set(sites.index[list(flagged)].tolist()) <= read
    calls = dict(
        zip(
            genotypes.rows.tolist(),
            genotypes.likelihoods.argmax(axis=1).tolist(),
            strict=True,
        )
    )
    assert [calls[int(sites.index[i])] for i in flagged] == [
        int(sample["genotypes"][i]) for i in flagged
    ]


@pytest.fixture(scope="module")
def _painted_cfasta_run(
    sample, _prebuilt_groups, person_cfasta, packaged_templates: Context
):
    outdir = sample["reflib"].parent / "_painted_cfasta_out"
    folder = sample["reflib"] / "ancestry"
    dest = folder / ancestry_reference.PAINTING_NAME
    v2 = folder / ancestry_reference.REGIONS_NAME
    with pytest.MonkeyPatch.context() as patch:
        install_tool_version_cache(patch)
        install_fast_htslib_queries(patch)
        patch.setattr(ancestry_reference, "SHA256", sample["sha256"])
        shutil.copyfile(_prebuilt_groups["paint"], dest)
        patch.setattr(
            ancestry_reference, "PAINTING_SHA256", _prebuilt_groups["paint_sha"]
        )
        shutil.copyfile(_prebuilt_groups["v2"], v2)
        patch.setattr(ancestry_reference, "REGIONS_SHA256", _prebuilt_groups["v2_sha"])
        params = api.AncestryAdmixtureParams(
            input=person_cfasta,
            ref=sample["fasta"],
            build="hg38",
            bootstrap=0,
            threads=2,
            outdir=outdir,
            paint="continental",
        )
        result = packaged_templates.copy().run(
            api.ancestry.admixture, params, check=False
        )
    dest.unlink(missing_ok=True)
    v2.unlink(missing_ok=True)
    return result, outdir


@pytest.fixture(scope="module")
def _shallow_plain_run(
    sample, _prebuilt_groups, shallow_bam, packaged_templates: Context
):
    root = sample["reflib"].parent / "_shallow_plain"
    bam = _copy_bam(shallow_bam, root / "shallow.bam")
    outdir = root / "out"
    folder = sample["reflib"] / "ancestry"
    dest = folder / ancestry_reference.PAINTING_NAME
    v2 = folder / ancestry_reference.REGIONS_NAME
    with pytest.MonkeyPatch.context() as patch:
        install_tool_version_cache(patch)
        install_fast_htslib_queries(patch)
        patch.setattr(ancestry_reference, "SHA256", sample["sha256"])
        shutil.copyfile(_prebuilt_groups["paint"], dest)
        patch.setattr(
            ancestry_reference, "PAINTING_SHA256", _prebuilt_groups["paint_sha"]
        )
        shutil.copyfile(_prebuilt_groups["v2"], v2)
        patch.setattr(ancestry_reference, "REGIONS_SHA256", _prebuilt_groups["v2_sha"])
        params = api.AncestryAdmixtureParams(
            input=bam,
            ref=sample["fasta"],
            build="hg38",
            bootstrap=0,
            threads=2,
            outdir=outdir,
        )
        result = packaged_templates.copy().run(
            api.ancestry.admixture, params, check=False
        )
    dest.unlink(missing_ok=True)
    v2.unlink(missing_ok=True)
    return result, outdir


@needs_htslib
def test_paint_writes_segments_metrics_and_a_karyogram(_painted_cfasta_run):
    result, outdir = _painted_cfasta_run
    assert result.exit_code == 0, result.error
    table = outdir / "person.ancestry.painting.tsv"
    rows = _segments(table)
    assert rows and {r["chromosome"] for r in rows} == {"1", "2", "3"}
    painted = {r["copy_1"] for r in rows} | {r["copy_2"] for r in rows}
    assert painted == {"Component 1 of 7", "Component 2 of 7"}
    metrics = result.metrics
    assert metrics["ancestry_painting_view"] == "continental"
    assert metrics["ancestry_painting_sites"] == 3300
    assert metrics["ancestry_painting_component_1_of_7"] == pytest.approx(0.5, abs=0.1)
    assert metrics["ancestry_painting_component_1_of_7"] + metrics[
        "ancestry_painting_component_2_of_7"
    ] == pytest.approx(1.0, abs=1e-3)
    assert any(o.role == "ancestry_painting" for o in result.outputs)
    card = render_card(result)
    assert "Chromosome painting: Continental (K=7)" in card
    assert "isn't phased" in card


def test_painting_v3_holds_k7_and_k12_admixture_frequencies(sample, groups):
    reference = ancestry_reference.PaintingReference(groups["file"])
    base_ref = ancestry_reference.AncestryReference(
        sample["reflib"] / "ancestry" / ancestry_reference.NAME
    )
    for k in (7, 12):
        assert [c.name for c in reference.components(k)] == [
            c.name for c in base_ref.components(k)
        ]
        assert np.allclose(reference.frequencies(k), base_ref.frequencies(k), atol=1e-4)
    assert np.allclose(
        reference.allele_frequency(), reference.frequencies(7).mean(axis=1)
    )
    assert reference.temper == pytest.approx(0.25)


@needs_htslib
def test_microarray_kit_is_painted(tmp_path, sample, raw_kit, run_admixture):
    raw = Path(shutil.copyfile(raw_kit, tmp_path / "kit.txt"))
    result = run_admixture(sample, raw, tmp_path / "out", paint="continental")
    assert result.exit_code == 0, result.error
    assert (tmp_path / "out" / "kit.ancestry.painting.tsv").is_file()


@needs_htslib
def test_painting_needs_its_file(tmp_path, sample, groups, raw_kit, run_admixture):
    groups["file"].unlink()
    raw = Path(shutil.copyfile(raw_kit, tmp_path / "kit.txt"))
    result = run_admixture(sample, raw, tmp_path / "out", paint="continental")
    assert result.exit_code != 0
    assert "chromosome painting reference" in str(result.error)
    assert not (tmp_path / "out" / "kit.ancestry.tsv").exists()


@needs_htslib
def test_painting_reuses_consensus_only_for_the_selected_sample(
    tmp_path, sample, run_admixture
):
    path = tmp_path / "pair.g.vcf.gz"
    lines = [
        "##fileformat=VCFv4.2",
        *(f"##contig=<ID={c},length={sample['length']}>" for c in sample["contigs"]),
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tA\tB",
    ]
    for (chrom, pos, ref, alt), dosage in zip(
        sample["sites"], sample["genotypes"], strict=True
    ):
        contig = sample["contigs"][chrom - 1]
        gt = ("0/0", "0/1", "1/1")[dosage]
        lines.append(
            f"{contig}\t{pos}\t.\t{ref}\t{alt},<NON_REF>\t50\tPASS\t.\tGT\t{gt}\t0/1"
        )
    fast_bgzip_index_text(path, "\n".join(lines) + "\n")

    def paint(name):
        return run_admixture(
            sample, path, tmp_path / "out", paint="continental", sample=name
        )

    first = paint("A")
    assert first.exit_code == 0, first.error
    second = paint("B")
    assert second.exit_code == 0, second.error
    assert any(o.role == _cfasta.ROLE for o in second.outputs)
    again = paint("B")
    assert again.exit_code == 0, again.error
    assert any(i.role == _cfasta.ROLE for i in again.inputs)
    assert "no sample named" in str(paint("missing").error)


@needs_htslib
def test_bam_is_painted_through_a_cfasta_made_once_and_reused(
    tmp_path, sample, deep_bam, run_admixture
):
    # The gVCF call needs the reference's build confirmed to choose ploidy.
    fasta = sample["fasta"]
    subprocess.run(
        [
            "samtools",
            "dict",
            "-a",
            "GRCh38",
            "-o",
            str(fasta.with_suffix(".dict")),
            str(fasta),
        ],
        check=True,
    )
    # Reads sit only around the sites: 60 at each is over 15x genome-wide, the
    # depth below which painting reads the alignment directly.
    bam = _copy_bam(deep_bam, tmp_path / "person.bam")
    out = tmp_path / "out"
    first = run_admixture(sample, bam, out, paint="continental")
    assert first.exit_code == 0, first.error
    made = out / "person.cfa.gz"
    assert made.is_file() and Path(f"{made}.fai").is_file()
    assert any(o.role == _cfasta.ROLE for o in first.outputs)
    # Making the cFASTA doesn't add consensus cfasta's metrics to the run's.
    assert "sample" not in first.metrics
    assert all(not k.startswith(("called_", "total_")) for k in first.metrics)
    assert (out / "person.ancestry.painting.tsv").is_file()
    stamp = made.stat().st_mtime_ns

    again = run_admixture(sample, bam, out, paint="continental")
    assert again.exit_code == 0, again.error
    assert made.stat().st_mtime_ns == stamp, "the existing cFASTA is reused"
    assert any(i.role == _cfasta.ROLE for i in again.inputs)
    assert set(again.metrics) == set(first.metrics)


@needs_htslib
def test_2257_shallow_bam_is_painted_from_its_reads_not_diploid_calls(
    tmp_path, sample, shallow_bam, _shallow_plain_run, run_admixture
):
    plain, _ = _shallow_plain_run
    bam = _copy_bam(shallow_bam, tmp_path / "shallow.bam")
    painted = run_admixture(sample, bam, tmp_path / "painted", paint="continental")
    assert plain.exit_code == painted.exit_code == 0, painted.error
    assert not (tmp_path / "painted" / "shallow.cfa.gz").exists()
    assert painted.metrics["ancestry_painting_sites"] > 0
    shares = {k: v for k, v in plain.metrics.items() if k.startswith("ancestry_k7_")}
    assert shares == {k: painted.metrics[k] for k in shares}


@needs_htslib
def test_2257_very_shallow_bam_is_painted_at_the_chip_sites(
    tmp_path, sample, shallow_bam, monkeypatch, run_admixture
):
    monkeypatch.setattr(_painting, "CHIP_DENSITY", 1.1)
    bam = _copy_bam(shallow_bam, tmp_path / "shallow.bam")
    result = run_admixture(sample, bam, tmp_path / "out", paint="continental")
    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_painting_reference"] == "chip"
    assert result.metrics["ancestry_painting_sites"] > 0


@needs_htslib
@pytest.mark.parametrize("folder", [False, True])
def test_2257_depth_is_read_with_the_resolved_fasta(
    tmp_path, sample, shallow_bam, monkeypatch, folder
):
    """Counting a long-read CRAM's depth decodes it, which needs the FASTA even
    when --ref is omitted or a library folder."""
    bam = _copy_bam(shallow_bam, tmp_path / "shallow.bam")
    fasta = str(sample["fasta"])
    monkeypatch.setattr(
        admixture, "ReferenceLibrary", lambda *_, **__: SimpleNamespace(fasta=fasta)
    )
    used = []

    def depths(_path, _outdir, ref):
        used.append(ref)
        return {"autosomes": 2.0}, "test"

    monkeypatch.setattr(admixture.genotype_qc, "target_depths", depths)
    ref = tmp_path if folder else None
    assert admixture._too_shallow_to_call(str(bam), tmp_path, ref)
    assert used == [fasta]


@needs_htslib
def test_2257_reused_cfasta_does_not_need_a_verified_fasta(
    tmp_path, sample, deep_bam, person_cfasta, run_admixture
):
    bam = _copy_bam(deep_bam, tmp_path / "person.bam")
    out = tmp_path / "out"
    out.mkdir()
    _copy_cfasta(person_cfasta, out / "person.cfa.gz")
    receipt = manifest_path(sample["fasta"])
    receipt.write_text("not a receipt", encoding="utf-8")
    try:
        result = run_admixture(sample, bam, out, paint="continental")
    finally:
        receipt.unlink()
    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_painting_sites"] > 0


@needs_htslib
def test_without_paint_a_bam_is_read_directly(
    tmp_path, sample, deep_bam, person_cfasta, run_admixture
):
    from wgsextract_cli.core import read_scope

    # A deep (>=15x) alignment without --paint runs targeted read likelihoods
    # directly instead of calling a full-genome gVCF to create a cFASTA.
    out_direct = tmp_path / "out-direct"
    result = run_admixture(sample, deep_bam, out_direct)
    assert result.exit_code == 0, result.error
    assert not (out_direct / f"{deep_bam.stem}.cfa.gz").exists()
    assert "ancestry_painting_sites" not in result.metrics

    # An untracked <stem>.cfa.gz (e.g. from another sample in a shared output
    # folder) must NEVER be auto-reused by stem+mtime alone without provenance.
    out_untracked = tmp_path / "out-untracked"
    out_untracked.mkdir()
    _copy_cfasta(person_cfasta, out_untracked / f"{deep_bam.stem}.cfa.gz")
    untracked_run = run_admixture(sample, deep_bam, out_untracked)
    assert untracked_run.exit_code == 0, untracked_run.error
    assert not any(i.role == _cfasta.ROLE for i in untracked_run.inputs)

    # A manifest-verified cFASTA produced from this exact BAM and reference IS
    # reused on non-paint admixture, while a different same-named BAM in the
    # same shared output folder or a changed reference declines reuse.
    from dataclasses import asdict

    from wgsextract_cli.core.result_files import FileRecord
    from wgsextract_cli.core.results import MANIFEST_SUFFIX, MANIFESTS_DIR

    out_shared = tmp_path / "out-shared"
    out_shared.mkdir()
    tracked_cfasta = out_shared / f"{deep_bam.stem}.cfa.gz"
    _copy_cfasta(person_cfasta, tracked_cfasta)
    manifests_dir = out_shared / MANIFESTS_DIR
    manifests_dir.mkdir()
    ref_desc = FileRecord.describe(sample["fasta"], role="reference")
    (manifests_dir / f"consensus_cfasta{MANIFEST_SUFFIX}").write_text(
        json.dumps(
            {
                "status": "ok",
                "inputs": [asdict(FileRecord.describe(deep_bam, role="input"))],
                "outputs": [asdict(FileRecord.describe(tracked_cfasta, role="output"))],
                "provenance": {
                    "reference": {
                        "path": str(sample["fasta"]),
                        "fingerprint": ref_desc.fingerprint,
                    },
                    "params": {"uncalled": "n"},
                },
            }
        ),
        encoding="utf-8",
    )

    reused = run_admixture(sample, deep_bam, out_shared)
    assert reused.exit_code == 0, reused.error
    assert any(i.role == _cfasta.ROLE for i in reused.inputs)

    # Second same-named BAM at a different path sharing out_shared must NOT
    # misattribute the first BAM's cFASTA.
    other_dir = tmp_path / "other_person"
    other_dir.mkdir()
    other_bam = other_dir / deep_bam.name
    shutil.copy2(deep_bam, other_bam)
    shutil.copy2(Path(f"{deep_bam}.bai"), Path(f"{other_bam}.bai"))
    other_run = run_admixture(sample, other_bam, out_shared)
    assert other_run.exit_code == 0, other_run.error
    assert not any(i.role == _cfasta.ROLE for i in other_run.inputs)

    # A changed reference path declines manifest reuse.
    alt_ref = tmp_path / "alt_ref.fa"
    alt_ref.write_bytes(sample["fasta"].read_bytes())
    assert (
        _cfasta.find_existing_cfasta(
            str(deep_bam), out_shared, ref=str(alt_ref), require_provenance=True
        )
        is None
    )

    # If the BGZF .gzi sidecar falls outside read_scope, decline reuse cleanly.
    gzi = out_shared / f"{deep_bam.stem}.cfa.gz.gzi"
    with read_scope.limited_to(lambda p: Path(p).resolve() != gzi.resolve()):
        assert (
            _cfasta.find_existing_cfasta(
                str(deep_bam),
                out_shared,
                ref=str(sample["fasta"]),
                require_provenance=True,
            )
            is None
        )


@needs_htslib
def test_chip_kit_is_painted_at_the_chip_sites(
    tmp_path, sample, raw_kit, monkeypatch, run_admixture
):
    # The kit's strand-checkable sites are about 73% of the reference's, chip
    # density once the threshold is raised to 90% (the fixture has too few sites
    # for a real chip's 12-20% to pass the minimum).
    monkeypatch.setattr(_painting, "CHIP_DENSITY", 0.9)
    raw = Path(shutil.copyfile(raw_kit, tmp_path / "kit.txt"))
    result = run_admixture(sample, raw, tmp_path / "out", paint="continental")
    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_painting_reference"] == "chip"
    assert result.metrics["ancestry_painting_sites"] == result.metrics["ancestry_sites"]
    manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    roles = {record["role"] for record in manifest["inputs"]}
    assert "ancestry_painting_reference" in roles


@needs_htslib
def test_whole_genome_density_paints_the_base_sites(_painted_cfasta_run):
    result, _ = _painted_cfasta_run
    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_painting_reference"] == "base"


@needs_htslib
def test_painting_file_for_another_base_is_not_used(
    tmp_path, sample, groups, raw_kit, run_admixture
):
    base = groups["file"].parent / ancestry_reference.NAME
    other = tmp_path / "other-base.npz"
    other.write_bytes(base.read_bytes() + b"x")
    dest = groups["file"]
    sha = painting_file(groups["regions"], dest, other)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ancestry_reference, "PAINTING_SHA256", sha)
        raw = Path(shutil.copyfile(raw_kit, tmp_path / "kit.txt"))
        result = run_admixture(sample, raw, tmp_path / "out", paint="continental")
    assert result.exit_code != 0
    assert "chromosome painting reference" in str(result.error)


@needs_htslib
def test_empty_chip_overlap_uses_base_painting_sites(
    tmp_path, sample, raw_kit, groups, monkeypatch, run_admixture
):
    import hashlib

    monkeypatch.setattr(_painting, "CHIP_DENSITY", 0.9)
    path = groups["file"]
    with np.load(path) as data:
        arrays = {key: data[key] for key in data.files}
    for key in arrays:
        if key.startswith("pos"):
            arrays[key] = arrays[key] + 1
    np.savez_compressed(path, **arrays)
    monkeypatch.setattr(
        ancestry_reference,
        "PAINTING_SHA256",
        hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    raw = Path(shutil.copyfile(raw_kit, tmp_path / "kit.txt"))
    result = run_admixture(sample, raw, tmp_path / "out", paint="continental")
    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_painting_reference"] == "base"
    assert result.metrics["ancestry_painting_sites"] > 0


@needs_htslib
def test_continental_painting_card_uses_k7_admixture_note(_painted_cfasta_run):
    result, _ = _painted_cfasta_run
    assert result.exit_code == 0, result.error
    html = render_card(result)
    assert "Chromosome painting: Continental (K=7)" in html
    assert "K=7 ADMIXTURE components" in html
    assert "anciently blended ancestry" in html
    assert "different reference grouping" not in html


@needs_htslib
def test_whole_genome_painting_works_without_painting_file(
    tmp_path, sample, person_cfasta, monkeypatch, run_admixture
):
    # Both continental (K=7) and sub-continental (K=12) painting use the base
    # reference directly on whole-genome inputs and do not require the
    # chip-site painting reference file.
    monkeypatch.setattr(ancestry_reference, "load_painting", lambda *a, **kw: None)
    path = _copy_cfasta(person_cfasta, tmp_path / "person.cfa.gz")
    for view, title, k_label in (
        ("continental", "Chromosome painting: Continental (K=7)", "K=7"),
        ("subcontinental", "Chromosome painting: Sub-continental (K=12)", "K=12"),
    ):
        result = run_admixture(sample, path, tmp_path / f"out_{view}", paint=view)
        assert result.exit_code == 0, result.error
        assert result.metrics["ancestry_painting_view"] == view
        assert result.metrics["ancestry_painting_reference"] == "base"
        html = render_card(result)
        assert title in html
        assert f"{k_label} ADMIXTURE components" in html


@needs_htslib
def test_subcontinental_painting_paints_microarray_and_sparse_inputs_at_chip_sites(
    tmp_path, sample, raw_kit, person_cfasta, groups, monkeypatch, run_admixture
):
    monkeypatch.setattr(_painting, "CHIP_DENSITY", 0.9)
    raw = Path(shutil.copyfile(raw_kit, tmp_path / "kit.txt"))
    kit_res = run_admixture(sample, raw, tmp_path / "kit_out", paint="subcontinental")
    assert kit_res.exit_code == 0, kit_res.error
    assert kit_res.metrics["ancestry_painting_view"] == "subcontinental"
    assert kit_res.metrics["ancestry_painting_reference"] == "chip"
    assert (tmp_path / "kit_out" / "kit.ancestry.painting.tsv").is_file()

    # Sparse non-microarray input also falls back to chip sites for K=12.
    monkeypatch.setattr(_painting, "CHIP_DENSITY", 1.01)
    path = _copy_cfasta(person_cfasta, tmp_path / "sparse.cfa.gz")
    sparse_res = run_admixture(
        sample, path, tmp_path / "sparse_out", paint="subcontinental"
    )
    assert sparse_res.exit_code == 0, sparse_res.error
    assert sparse_res.metrics["ancestry_painting_view"] == "subcontinental"
    assert sparse_res.metrics["ancestry_painting_reference"] == "chip"

    # Without the painting reference, microarray subcontinental painting fails cleanly.
    groups["file"].unlink()
    missing_res = run_admixture(
        sample, raw, tmp_path / "missing_out", paint="subcontinental"
    )
    assert missing_res.exit_code != 0
    assert "chromosome painting reference" in str(missing_res.error)
