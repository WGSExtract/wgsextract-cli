"""Tests for ``wgsextract microarray merge`` (2-10 file RAW superkit merge)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.fakes.in_process_cli import run_cli_in_process
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.microarray import revisions as _revisions
from wgsextract_cli.core.microarray.templates import _PACKAGED_TEMPLATES

_PACKAGED_TEMPLATES_RESOLVED = _PACKAGED_TEMPLATES.resolve()


def _shared_basetemp_cache(
    tmp_path_factory: pytest.TempPathFactory, namespace: str
) -> Path:
    basetemp = tmp_path_factory.getbasetemp()
    root = basetemp.parent if os.environ.get("PYTEST_XDIST_WORKER") else basetemp
    return root / f".wgse-{namespace}-cache"


def _prepare_vendor_export_ref(
    tmp_path_factory: pytest.TempPathFactory, dest: Path
) -> Path:
    """Build and cache minimal GRCh37 vendor templates for merge export tests.

    Includes the exact GRCh37 markers asserted by
    ``test_microarray_merge_vendor_exports_retire_html_and_build_guard`` plus
    20,000 uncalled autosomal probes in ``Ancestry_V2ab`` so the ``<0.01%``
    (``&lt;0.01%``) HTML escaping path is exercised identically to full templates.
    """
    head_src_v4 = _PACKAGED_TEMPLATES / "head" / "23andMe_V4.txt"
    head_src_anc = _PACKAGED_TEMPLATES / "head" / "Ancestry_V2ab.txt"
    v4_body = (
        b"rs12564807\t1\t734462\n"
        b"rs3131972\t1\t752721\n"
        b"i6019299\t1\t871267\n"
        b"rs147226614\t1\t878697\n"
        b"i6052728\t1\t878697\n"
    )
    anc_pad = "".join(
        f"rs_pad_{i}\t2\t{1_000_000 + i}\n" for i in range(20_000)
    ).encode("utf-8")
    anc_body = b"rs3131972\t1\t752721\n" + anc_pad

    hasher = hashlib.sha256()
    hasher.update(head_src_v4.read_bytes())
    hasher.update(b"\0")
    hasher.update(head_src_anc.read_bytes())
    hasher.update(b"\0")
    hasher.update(v4_body)
    hasher.update(b"\0")
    hasher.update(anc_body)
    digest = hasher.hexdigest()[:16]

    cache_root = _shared_basetemp_cache(tmp_path_factory, "microarray-merge-vendor-ref")
    entry = cache_root / digest
    ready = entry / ".ready"
    rel_files = (
        "raw_file_templates/head/23andMe_V4.txt",
        "raw_file_templates/head/Ancestry_V2ab.txt",
        "raw_file_templates/body/23andMe_V4.txt",
        "raw_file_templates/body/Ancestry_V2ab.txt",
    )

    def _is_ready() -> bool:
        return ready.is_file() and all((entry / rel).is_file() for rel in rel_files)

    if not _is_ready():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not _is_ready():
                staging = cache_root / f"{digest}.staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                try:
                    (staging / "raw_file_templates" / "head").mkdir(parents=True)
                    (staging / "raw_file_templates" / "body").mkdir(parents=True)
                    shutil.copy2(
                        head_src_v4,
                        staging / "raw_file_templates" / "head" / "23andMe_V4.txt",
                    )
                    shutil.copy2(
                        head_src_anc,
                        staging / "raw_file_templates" / "head" / "Ancestry_V2ab.txt",
                    )
                    (
                        staging / "raw_file_templates" / "body" / "23andMe_V4.txt"
                    ).write_bytes(v4_body)
                    (
                        staging / "raw_file_templates" / "body" / "Ancestry_V2ab.txt"
                    ).write_bytes(anc_body)
                    tmp_ready = staging / ".ready.tmp"
                    tmp_ready.write_bytes(b"ok\n")
                    tmp_ready.replace(staging / ".ready")
                    if entry.exists():
                        shutil.rmtree(entry)
                    staging.rename(entry)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging)

    for rel in rel_files:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(entry / rel, target)
    return dest


@pytest.fixture(autouse=True)
def _fast_microarray_merge_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)


@pytest.fixture
def merge_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., tuple[int, str, str]]:
    """Run ``microarray merge`` in-process without scanning packaged template bodies.

    Synthetic 1–165 marker kits never match packaged chips, so skipping only the
    packaged root during revision-ID refinement avoids parsing ~10M rows of
    packaged templates while keeping full catalogue loading, sketch scoring,
    build checks, and any non-packaged ``--ref`` templates real.
    """
    real_template_ids = _revisions.template_ids

    def _template_ids_non_packaged(
        format_name: str, roots: Sequence[str]
    ) -> frozenset[str] | None:
        non_packaged: list[str] = []
        for root in roots:
            try:
                resolved = Path(root).resolve()
            except OSError:
                continue
            if resolved != _PACKAGED_TEMPLATES_RESOLVED:
                non_packaged.append(root)
        if not non_packaged:
            return None
        return real_template_ids(format_name, non_packaged)

    monkeypatch.setattr(_revisions, "template_ids", _template_ids_non_packaged)

    def merge(*args: object) -> tuple[int, str, str]:
        return run_cli_in_process(["microarray", "merge", *(str(a) for a in args)])

    return merge


def _parse_superkit(path) -> dict[tuple[str, int, str], tuple[str, str]]:
    """Return ``{(chrom, pos, kind): (rsid, genotype)}`` from a 4-col superkit."""
    out: dict[tuple[str, int, str], tuple[str, str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        rsid, chrom, pos, gt = line.split("\t")
        kind = "indel" if gt[0] in ("I", "D") else "snv"
        out[(chrom, int(pos), kind)] = (rsid, gt)
    return out


def test_microarray_merge_par_haploid_x_and_conflict_policies(tmp_path, merge_cli):
    # File 1: AncestryDNA 5-col male (explicit chr 25 PAR, doubled non-PAR X/Y/MT)
    f1 = tmp_path / "ancestry_male.txt"
    f1_lines = [
        "#AncestryDNA raw data download",
        "#Data is collected using GRCh37 / build 37",
        "rsid\tchromosome\tposition\tallele1\tallele2",
        "rs100\t1\t100000\tA\tG",  # agrees across all 3 (GA in F2, AG in F3)
        "rs101\t1\t200000\t0\t0",  # no-call in F1, filled by F2 (CC)
        "rs102\t1\t300000\tA\tA",  # 2-of-3 conflict: F1=AA, F2=GG, F3=GG
        "rs103\t1\t400000\tA\tA",  # 2-way tie conflict (F1=AA, F2=TT strand flip, F3=no-call)
        "rs104\t1\t500000\t0\t0",  # no-call in all files -> preserved as --
        "i_indel\t1\t100000\tI\tI",  # InDel at same pos as rs100 -> must NOT collide!
        "rs_par1\t25\t150000\tA\tG",  # diploid XY PAR (matches F2 X:150000 GA)
        "rs_par2\t25\t250000\tC\tC",  # diploid XY PAR conflict vs F2 C (1-letter)
    ]
    for i in range(55):
        f1_lines.append(f"rs_x_{i}\t23\t{5_000_000 + i * 100}\tG\tG")
    f1_lines.append("rs_y1\t24\t7985781\tC\tC")
    f1_lines.append("rs_mt1\t26\t73\tA\tA")
    f1.write_text("\n".join(f1_lines) + "\n", encoding="utf-8")

    # File 2: 23andMe zipped male (PAR lumped in X, single-letter X/Y/MT, vendor IDs)
    f2_lines = [
        "# This data file generated by 23andMe",
        "# reference human assembly build 37",
        "# rsid\tchromosome\tposition\tgenotype",
        "i100\t1\t100000\tGA",  # vendor ID; merged rsid should prefer rs100
        "rs101\t1\t200000\tCC",  # fills F1's no-call
        "rs102\t1\t300000\tGG",
        "rs103\t1\t400000\tTT",
        "rs104\t1\t500000\t--",
        "rs200\t2\t900000\tCT",  # unique to F2
        "rs_par1\tX\t150000\tGA",
        "rs_par2\tX\t250000\tC",
    ]
    for i in range(55):
        f2_lines.append(f"rs_x_{i}\tX\t{5_000_000 + i * 100}\tG")
    f2_lines.append("rs_y1\tY\t7985781\tC")
    f2_lines.append("rs_mt1\tMT\t73\tA")
    f2_zip = tmp_path / "23andme_male.zip"
    with zipfile.ZipFile(f2_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("23andme_male.txt", "\n".join(f2_lines) + "\n")

    # File 3: MyHeritage CSV (breaks tie on rs102 -> GG; adds unique chr3 marker)
    f3 = tmp_path / "myheritage.csv"
    f3.write_text(
        "# MyHeritage DNA raw data\n"
        "# build 37\n"
        "RSID,CHROMOSOME,POSITION,RESULT\n"
        '"rs100","1","100000","AG"\n'
        '"rs102","1","300000","GG"\n'
        '"rs103","1","400000","--"\n'
        '"rs300","3","123456","TT"\n',
        encoding="utf-8",
    )

    # 1) Default policy: nocall
    out_nc = tmp_path / "out_nocall"
    rc, stdout, stderr = merge_cli(
        f1, f2_zip, f3, "--outdir", out_nc, "--card", "--json"
    )
    assert rc == 0, stderr
    details = json.loads(stdout)["details"]
    assert details["build"] == "GRCh37"
    assert details["inferred_sex"] == "Male (XY)"
    assert details["par_reconciled"] is True
    assert details["conflicts"] == 3  # rs102, rs103, rs_par2
    assert details["conflicts_resolved_called"] == 0

    by_chr = {c["chrom"]: c for c in details["chromosomes"]}
    assert by_chr["XY"]["ploidy_mode"] == "diploid"
    assert by_chr["XY"]["agreed"] == 1
    assert by_chr["XY"]["conflicts"] == 1
    assert by_chr["X"]["ploidy_mode"] == "haploid"
    assert by_chr["X"]["agreed"] == 55
    assert by_chr["X"]["conflicts"] == 0
    assert by_chr["Y"]["ploidy_mode"] == "haploid"
    assert by_chr["MT"]["ploidy_mode"] == "haploid"

    superkit_nc = out_nc / "ancestry_male_merged.txt"
    assert superkit_nc.is_file()
    assert (out_nc / "ancestry_male_merged_conflicts.tsv").is_file()
    assert (out_nc / "ancestry_male_merged_merge.html").is_file()
    assert (out_nc / "ancestry_male_merged_merge.card.html").is_file()

    rows_nc = _parse_superkit(superkit_nc)
    assert rows_nc[("1", 100000, "snv")] == ("rs100", "AG")
    assert rows_nc[("1", 100000, "indel")] == ("i_indel", "II")
    assert rows_nc[("1", 200000, "snv")] == ("rs101", "CC")
    assert rows_nc[("1", 300000, "snv")] == ("rs102", "--")
    assert rows_nc[("1", 400000, "snv")] == ("rs103", "--")
    assert rows_nc[("1", 500000, "snv")] == ("rs104", "--")
    assert rows_nc[("2", 900000, "snv")] == ("rs200", "CT")
    assert rows_nc[("3", 123456, "snv")] == ("rs300", "TT")
    # XY PAR written on chr X in superkit; male haploid X/Y/MT canonicalized to 2-letter
    assert rows_nc[("X", 150000, "snv")] == ("rs_par1", "AG")
    assert rows_nc[("X", 250000, "snv")] == ("rs_par2", "--")
    assert rows_nc[("X", 5000000, "snv")] == ("rs_x_0", "GG")
    assert rows_nc[("Y", 7985781, "snv")] == ("rs_y1", "CC")
    assert rows_nc[("MT", 73, "snv")] == ("rs_mt1", "AA")

    notes = {c["rsid"]: c["notes"] for c in details["conflicting_snps"]}
    assert "possible strand flip" in notes["rs103"]

    # 2) Priority policy: File 1 wins conflicts
    out_pr = tmp_path / "out_priority"
    rc, stdout, stderr = merge_cli(
        f1,
        f2_zip,
        f3,
        "--conflict",
        "priority",
        "--output",
        "prio_kit",
        "--no-html",
        "--outdir",
        out_pr,
        "--json",
    )
    assert rc == 0, stderr
    rows_pr = _parse_superkit(out_pr / "prio_kit.txt")
    assert rows_pr[("1", 300000, "snv")] == ("rs102", "AA")
    assert rows_pr[("1", 400000, "snv")] == ("rs103", "AA")
    assert rows_pr[("X", 250000, "snv")] == ("rs_par2", "CC")

    # 3) Majority policy: 2-of-3 GG wins on rs102, 2-way tie rs103 falls back to --
    out_maj = tmp_path / "out_majority"
    rc, stdout, stderr = merge_cli(
        f1,
        f2_zip,
        f3,
        "--conflict",
        "majority",
        "--no-html",
        "--outdir",
        out_maj,
        "--json",
    )
    assert rc == 0, stderr
    maj_details = json.loads(stdout)["details"]
    assert maj_details["conflicts"] == 3
    assert maj_details["conflicts_resolved_called"] == 1
    rows_maj = _parse_superkit(out_maj / "ancestry_male_merged.txt")
    assert rows_maj[("1", 300000, "snv")] == ("rs102", "GG")
    assert rows_maj[("1", 400000, "snv")] == ("rs103", "--")
    assert rows_maj[("X", 250000, "snv")] == ("rs_par2", "--")


def test_microarray_merge_bounds_and_mixed_build_rejection(tmp_path, merge_cli):
    files = []
    for i in range(11):
        p = tmp_path / f"kit_{i}.txt"
        p.write_text(
            f"# build 37\nrs_shared\t1\t10000\tAA\nrs_u_{i}\t1\t{20000 + i * 10}\tCC\n",
            encoding="utf-8",
        )
        files.append(p)

    # Fewer than 2 files -> usage error (exit 2)
    rc, _, _ = merge_cli(files[0])
    assert rc == 2

    # More than 10 files -> usage error (exit 2)
    rc, _, _ = merge_cli(*files)
    assert rc == 2

    # Exactly 10 files -> succeeds cleanly with all 10 unique markers + 1 shared
    out10 = tmp_path / "out_10"
    rc, stdout, stderr = merge_cli(
        *files[:10], "--outdir", out10, "--no-html", "--json"
    )
    assert rc == 0, stderr
    d10 = json.loads(stdout)["details"]
    assert len(d10["inputs"]) == 10
    assert d10["total_snps"] == 11
    assert d10["called_snps"] == 11
    assert d10["multi_file_agreed"] == 1
    assert d10["single_file_called"] == 10

    # Mixed builds (GRCh37 + GRCh38) -> rejected with clear error (exit 1)
    hg38 = tmp_path / "kit_hg38.txt"
    hg38.write_text(
        "# reference human assembly build 38\nrs1\t1\t10000\tAA\n", encoding="utf-8"
    )
    rc, _, stderr = merge_cli(files[0], hg38, "--outdir", tmp_path / "m")
    assert rc == 1
    assert "different reference genome builds" in stderr

    # PR #1849 regression: headerless unrecognized file (assumed default build)
    # must be rejected instead of silently merged as GRCh37.
    unknown_build = tmp_path / "kit_unknown_build.txt"
    unknown_build.write_text("rs1\t1\t10000\tAA\n", encoding="utf-8")
    rc, _, stderr = merge_cli(files[0], unknown_build, "--outdir", tmp_path / "m_unk")
    assert rc == 1
    assert "Cannot determine the reference genome build" in stderr


def test_microarray_merge_vendor_exports_retire_html_and_build_guard(
    tmp_path, tmp_path_factory, merge_cli
):
    # Real GRCh37 markers in 23andMe_V4 and Ancestry_V2ab templates,
    # covering SNV/InDel collisions and PR #1849 regressions in one export pass:
    # - rs3131972 (1:752721): called SNV + colliding InDel keeps SNV call (AG).
    # - rs12564807 (1:734462): all-no-call SNV + colliding called InDel stays --
    #   and the InDel never fills the SNV template probe.
    # - i_alias_a + i6019299 (1:871267): all contributing InDel alias IDs are
    #   carried into template export (not just the surviving display rsID).
    # - rs147226614 + i6052728 (1:878697): colliding no-call InDel sharing a
    #   coordinate with a called SNV stays -- instead of inheriting AG.
    ref_dir = _prepare_vendor_export_ref(tmp_path_factory, tmp_path / "vendor_ref")
    k1 = tmp_path / "k1.txt"
    k2 = tmp_path / "k2.txt"
    k1.write_bytes(
        b"# build 37\n"
        b"rs12564807\t1\t734462\t--\n"
        b"i_indel_nc\t1\t734462\tII\n"
        b"rs3131972\t1\t752721\tAG\n"
        b"i_indel_col\t1\t752721\tII\n"
        b"i_alias_a\t1\t871267\tII\n"
        b"rs147226614\t1\t878697\tAG\n"
        b"i6052728\t1\t878697\t--\n"
    )
    k2.write_bytes(
        b"# build 37\n"
        b"rs12564807\t1\t734462\t--\n"
        b"rs3131972\t1\t752721\tGA\n"
        b"i6019299\t1\t871267\tII\n"
        b"rs147226614\t1\t878697\tGA\n"
        b"rs9999999\t2\t50000\tTT\n"
    )

    outdir = tmp_path / "out_vendor"
    rc, stdout, stderr = merge_cli(
        k1,
        k2,
        "--ref",
        ref_dir,
        "--formats",
        "23andme_v4,ancestry_v2",
        "--outdir",
        outdir,
        "--json",
    )
    assert rc == 0, stderr
    details = json.loads(stdout)["details"]
    exports = {e["format_name"]: e for e in details["vendor_exports"]}
    assert set(exports) == {"23andMe_V4", "Ancestry_V2ab"}
    assert exports["23andMe_V4"]["autosomal_called"] >= 1
    assert exports["Ancestry_V2ab"]["autosomal_called"] >= 1
    merged_rows = _parse_superkit(outdir / "k1_merged.txt")
    assert merged_rows[("1", 734462, "snv")] == ("rs12564807", "--")
    assert merged_rows[("1", 734462, "indel")] == ("i_indel_nc", "II")
    v4_path = outdir / "k1_merged_23andMe_V4.txt"
    anc_path = outdir / "k1_merged_Ancestry_V2ab.txt"
    assert v4_path.is_file()
    assert anc_path.is_file()
    v4_text = v4_path.read_text(encoding="utf-8")
    assert "rs3131972\t1\t752721\tAG" in v4_text
    assert "rs12564807\t1\t734462\t--" in v4_text
    assert "rs12564807\t1\t734462\tII" not in v4_text
    assert "i6019299\t1\t871267\tII" in v4_text
    assert "rs147226614\t1\t878697\tAG" in v4_text
    assert "i6052728\t1\t878697\t--" in v4_text
    assert "i6052728\t1\t878697\tAG" not in v4_text
    assert "rs3131972\t1\t752721\tA\tG" in anc_path.read_text(encoding="utf-8")
    html_text = (outdir / "k1_merged_merge.html").read_text(encoding="utf-8")
    assert "(&lt;0.01%)" in html_text
    assert "(<0.01%)" not in html_text  # escaped as (&lt;0.01%)

    # Re-running with --no-html and no --formats retires stale HTML AND stale vendor files.
    rc, _, stderr = merge_cli(k1, k2, "--outdir", outdir, "--no-html")
    assert rc == 0, stderr
    assert not (outdir / "k1_merged_merge.html").exists()
    assert not v4_path.exists()
    assert not anc_path.exists()

    # Overwriting or retiring an input file via --output is refused cleanly (exit 2).
    rc, _, stderr = merge_cli(k1, k2, "--output", k1)
    assert rc == 2
    assert "overwrite an input file" in stderr
    assert k1.is_file()

    # PR #1849 regression: --output matching an input with another vendor format
    # must NOT delete the input through stale-file retirement.
    rc, _, stderr = merge_cli(k1, k2, "--output", k1, "--formats", "ancestry")
    assert rc == 2
    assert "matches an input file" in stderr
    assert k1.is_file()

    # Input matching a stale vendor-export filename is also protected from retirement.
    ftdna_in = tmp_path / "protect_FTDNA.csv"
    ftdna_in.write_text(
        '# build 37\nRSID,CHROMOSOME,POSITION,RESULT\n"rs1","1","10000","AA"\n',
        encoding="utf-8",
    )
    rc, _, stderr = merge_cli(
        ftdna_in, k2, "--output", tmp_path / "protect", "--formats", "ancestry"
    )
    assert rc == 2
    assert "matches an input file" in stderr
    assert ftdna_in.is_file()

    # PR #1849 regression: case-variant / samefile input collision is caught too
    # (on case-insensitive filesystems, K1.TXT resolves to the same file as k1.txt).
    k1_upper = tmp_path / "K1.TXT"
    if k1_upper.exists() and k1_upper.samefile(k1):
        rc, _, stderr = merge_cli(k1, k2, "--output", k1_upper)
        assert rc == 2
        assert "overwrite an input file" in stderr
        assert k1.is_file()

    # Exporting GRCh37 vendor template from GRCh38 inputs is rejected cleanly.
    g1 = tmp_path / "g38_1.txt"
    g2 = tmp_path / "g38_2.txt"
    g1.write_text("# build 38\nrs1\t1\t10000\tAA\n", encoding="utf-8")
    g2.write_text("# build 38\nrs1\t1\t10000\tAA\n", encoding="utf-8")
    rc, _, stderr = merge_cli(
        g1, g2, "--formats", "23andme_v3", "--outdir", tmp_path / "out_g38"
    )
    assert rc == 1
    assert "GRCh38" in stderr


def test_microarray_merge_sex_mismatch_and_100_conflict_omission(tmp_path, merge_cli):
    f_fem = tmp_path / "female.txt"
    f_mal = tmp_path / "male.txt"
    fem_lines = ["# build 37"]
    mal_lines = ["# build 37"]
    # 105 autosomal conflicts -> >= 100 omits inline list while writing all to TSV
    for i in range(105):
        fem_lines.append(f"rs_c_{i}\t1\t{100_000 + i * 10}\tAA")
        mal_lines.append(f"rs_c_{i}\t1\t{100_000 + i * 10}\tGG")
    # 60 non-PAR X probes: female 33% het vs male 1-letter haploid -> sex_mismatch warning
    for i in range(60):
        fem_lines.append(
            f"rs_x_{i}\tX\t{5_000_000 + i * 100}\t{'AG' if i % 3 == 0 else 'AA'}"
        )
        mal_lines.append(f"rs_x_{i}\tX\t{5_000_000 + i * 100}\tA")
    f_fem.write_text("\n".join(fem_lines) + "\n", encoding="utf-8")
    f_mal.write_text("\n".join(mal_lines) + "\n", encoding="utf-8")

    outdir = tmp_path / "out_many"
    rc, stdout, stderr = merge_cli(f_fem, f_mal, "--outdir", outdir, "--json")
    assert rc == 0, stderr
    payload = json.loads(stdout)
    warning_codes = {w["code"] for w in payload["warnings"]}
    assert "raw_merge_sex_mismatch" in warning_codes
    details = payload["details"]
    assert details["conflicts_inline"] is False
    assert details["conflicting_snps"] == []
    by_chr = {c["chrom"]: c for c in details["chromosomes"]}
    assert by_chr["X"]["ploidy_mode"] == "diploid"
    tsv_lines = (
        (outdir / "female_merged_conflicts.tsv")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    assert len(tsv_lines) == details["conflicts"] + 1
    html_text = (outdir / "female_merged_merge.html").read_text(encoding="utf-8")
    assert "omitted from inline report" in html_text
    assert "rs_c_0" not in html_text


def test_microarray_merge_strand_quirk_conditional_normalization(tmp_path, monkeypatch):
    from wgsextract_cli.core.microarray import quirks, revisions
    from wgsextract_cli.core.microarray.raw_merge import merge_raw_files

    f1 = tmp_path / "rev_vendor.txt"
    f2 = tmp_path / "fwd_vendor.txt"
    f1.write_text(
        "# build 37\n"
        "rs_q1\t1\t1000\tAA\n"  # reverse-strand reported (AG) vs forward TT -> consensus TT
        "rs_q2\t1\t2000\tAA\n"  # already matching forward AA vs AA -> stays AA (no false conflict)
        "rs_q3\t1\t3000\tAA\n",  # true disagreement AA vs CC -> stays conflict
        encoding="utf-8",
    )
    f2.write_text(
        "# build 37\n"
        "rs_q1\t1\t1000\tTT\n"
        "rs_q2\t1\t2000\tAA\n"
        "rs_q3\t1\t3000\tCC\n"
        "rs_extra\t1\t4000\tGG\n",
        encoding="utf-8",
    )

    fp1 = revisions.fingerprint(
        [("rs_q1", "1", "1000"), ("rs_q2", "1", "2000"), ("rs_q3", "1", "3000")]
    )
    fp2 = revisions.fingerprint(
        [
            ("rs_q1", "1", "1000"),
            ("rs_q2", "1", "2000"),
            ("rs_q3", "1", "3000"),
            ("rs_extra", "1", "4000"),
        ]
    )
    cat_path = tmp_path / "catalogue.json"
    cat_path.write_text(
        json.dumps(
            {
                "format": "wgsextract-chip-revisions",
                "version": 1,
                "revisions": [
                    {
                        "id": "test_rev_v1",
                        "vendor": "TestVendor",
                        "chip": "v1",
                        "revision": "v1",
                        "kind": "export",
                        "build": "GRCh37",
                        "markers": fp1.markers,
                        "ids_sha256": fp1.ids_sha256,
                        "sites_sha256": fp1.sites_sha256,
                        "sketch": revisions.encode_sketch(fp1.sketch),
                        "source": "test",
                        "declares_vendor": False,
                    },
                    {
                        "id": "test_ref_v1",
                        "vendor": "TestRef",
                        "chip": "v1",
                        "revision": "v1",
                        "kind": "export",
                        "build": "GRCh37",
                        "markers": fp2.markers,
                        "ids_sha256": fp2.ids_sha256,
                        "sites_sha256": fp2.sites_sha256,
                        "sketch": revisions.encode_sketch(fp2.sketch),
                        "source": "test",
                        "declares_vendor": False,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    strand_path = tmp_path / "strand.tsv"
    strand_path.write_text(
        "#revision\tid\tchrom\tposition\treported\tforward\tfixed_in\ttemplates\texports\tconfirmed_by\n"
        "test_rev_v1\trs_q1\t1\t1000\tAG\tCT\t.\t.\t10\ttest_ref_v1\n"
        "test_rev_v1\trs_q2\t1\t2000\tAG\tCT\t.\t.\t10\ttest_ref_v1\n"
        "test_rev_v1\trs_q3\t1\t3000\tAG\tCT\t.\t.\t10\ttest_ref_v1\n",
        encoding="utf-8",
    )
    custom_cat = revisions.load_catalogue(cat_path)
    monkeypatch.setattr(revisions, "load_catalogue", lambda _path=cat_path: custom_cat)
    monkeypatch.setattr(quirks, "STRAND_TABLE", strand_path)
    quirks.load_strand_quirks.cache_clear()
    try:
        summary, rows = merge_raw_files([f1, f2])
    finally:
        quirks.load_strand_quirks.cache_clear()

    by_id = {r.rsid: r.genotype for r in rows}
    assert summary.strand_normalized == 1
    assert summary.conflicts == 1
    assert by_id["rs_q1"] == "TT"
    assert by_id["rs_q2"] == "AA"
    assert by_id["rs_q3"] == "--"
    assert by_id["rs_extra"] == "GG"


def test_microarray_merge_out_of_par_25_and_intra_file_duplicates(tmp_path, merge_cli):
    # 1. Explicit chr 25 outside GRCh37 PAR1/PAR2 (e.g. X:2852900) overlapping
    #    chr X in another vendor must merge into ONE row (no duplicate X rows).
    # 2. Intra-file conflicting duplicates in F1 (AA + GG) vs clean GG in F2/F3:
    #    majority resolves to GG (2/3), priority picks earliest unambiguous (F2:GG),
    #    and conflicts record exposes F1:AA/GG.
    f1 = tmp_path / "f1.txt"
    f2 = tmp_path / "f2.txt"
    f3 = tmp_path / "f3.txt"
    f1.write_text(
        "# build 37\n"
        "rs_xtr\t25\t2852900\tAG\n"
        "rs_dup_a\t1\t50000\tAA\n"
        "rs_dup_b\t1\t50000\tGG\n",
        encoding="utf-8",
    )
    f2.write_text(
        "# build 37\nrs_xtr\tX\t2852900\tGA\nrs_dup_a\t1\t50000\tGG\n",
        encoding="utf-8",
    )
    f3.write_text("# build 37\nrs_dup_a\t1\t50000\tGG\n", encoding="utf-8")

    out_maj = tmp_path / "out_maj"
    rc, stdout, stderr = merge_cli(
        f1, f2, f3, "--conflict", "majority", "--no-html", "--outdir", out_maj, "--json"
    )
    assert rc == 0, stderr
    details = json.loads(stdout)["details"]
    assert details["total_snps"] == 2
    assert details["conflicts"] == 1
    conflict = details["conflicting_snps"][0]
    assert conflict["file_calls"]["F1"] == "AA/GG"
    assert conflict["resolved"] == "GG"

    superkit_lines = [
        line
        for line in (out_maj / "f1_merged.txt").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    assert len(superkit_lines) == 2
    rows = _parse_superkit(out_maj / "f1_merged.txt")
    assert rows[("X", 2852900, "snv")] == ("rs_xtr", "AG")
    assert rows[("1", 50000, "snv")] == ("rs_dup_a", "GG")

    # Under priority, F1 self-conflicts so earliest unambiguous F2 (GG) wins.
    out_pr = tmp_path / "out_pr"
    rc, _, stderr = merge_cli(
        f1, f2, "--conflict", "priority", "--no-html", "--outdir", out_pr
    )
    assert rc == 0, stderr
    assert _parse_superkit(out_pr / "f1_merged.txt")[("1", 50000, "snv")] == (
        "rs_dup_a",
        "GG",
    )


def test_microarray_merge_four_common_vendor_styles(tmp_path, merge_cli):
    # Verify all four common vendor superkit styles (23andme, ancestry, ftdna,
    # myheritage) write the full union in each vendor's native format.
    a1 = tmp_path / "m1.txt"
    a2 = tmp_path / "m2.txt"
    lines1 = [
        "# build 37",
        "rs1\t1\t10000\tAG",
        "rs_nc\t1\t20000\t--",
        "rs_par\t25\t150000\tCT",
        "rs_par_single\t25\t160000\tC",
        "rs_y\t24\t7985781\tG",
        "rs_mt\t26\t73\tA",
    ]
    lines2 = [
        "# build 37",
        "rs1\t1\t10000\tGA",
        "rs_nc\t1\t20000\t--",
        "rs_par\tX\t150000\tTC",
        "rs_y\tY\t7985781\tGG",
        "rs_mt\tMT\t73\tAA",
    ]
    for i in range(55):
        lines1.append(f"rs_x_{i}\t23\t{5_000_000 + i * 100}\tGG")
        lines2.append(f"rs_x_{i}\tX\t{5_000_000 + i * 100}\tG")
    a1.write_text("\n".join(lines1) + "\n", encoding="utf-8")
    a2.write_text("\n".join(lines2) + "\n", encoding="utf-8")

    outdir = tmp_path / "out_styles"
    rc, stdout, stderr = merge_cli(
        a1,
        a2,
        "--formats",
        "23andme,ancestry,ftdna,myheritage",
        "--output",
        "superkit",
        "--no-html",
        "--outdir",
        outdir,
        "--json",
    )
    assert rc == 0, stderr
    details = json.loads(stdout)["details"]
    export_names = {e["format_name"] for e in details["vendor_exports"]}
    assert export_names == {"23andMe", "AncestryDNA", "FTDNA", "MyHeritage"}

    # Default superkit.txt is not written separately when explicit multi-vendor styles are requested.
    assert not (outdir / "superkit.txt").exists()

    t23 = (outdir / "superkit_23andMe.txt").read_text(encoding="utf-8")
    assert "rs_par\tX\t150000\tCT\n" in t23
    assert "rs_x_0\tX\t5000000\tG\n" in t23  # single-letter male haploid X
    assert "rs_y\tY\t7985781\tG\n" in t23

    anc = (outdir / "superkit_AncestryDNA.txt").read_text(encoding="utf-8")
    assert "rs1\t1\t10000\tA\tG\n" in anc
    assert "rs_nc\t1\t20000\t0\t0\n" in anc
    assert "rs_par\t25\t150000\tC\tT\n" in anc
    assert "rs_par_single\t25\t160000\t0\t0\n" in anc
    assert "rs_x_0\t23\t5000000\tG\tG\n" in anc
    assert "rs_y\t24\t7985781\tG\tG\n" in anc
    assert "rs_mt\t26\t73\tA\tA\n" in anc

    ftdna = (outdir / "superkit_FTDNA.csv").read_text(encoding="utf-8")
    assert "# Reference human assembly: GRCh37\n" in ftdna
    assert '"rs_par","XY","150000","CT"\n' in ftdna
    assert '"rs_par_single","XY","160000","--"\n' in ftdna
    assert '"rs_x_0","X","5000000","GG"\n' in ftdna

    mh = (outdir / "superkit_MyHeritage.csv").read_text(encoding="utf-8")
    assert '"rs_par","X","150000","CT"\n' in mh
    assert '"rs_par_single","X","160000","--"\n' in mh
    assert '"rs_nc","1","20000","--"\n' in mh

    # PR #1849 regression: explicit sole --formats 23andme uses native single-letter
    # male haploid encoding (matching multi-vendor --formats 23andme,ancestry).
    out_23_only = tmp_path / "out_23_only"
    rc, _, stderr = merge_cli(
        a1,
        a2,
        "--formats",
        "23andme",
        "--output",
        "superkit",
        "--no-html",
        "--outdir",
        out_23_only,
    )
    assert rc == 0, stderr
    t23_only = (out_23_only / "superkit.txt").read_text(encoding="utf-8")
    assert "rs_par\tX\t150000\tCT\n" in t23_only
    assert "rs_x_0\tX\t5000000\tG\n" in t23_only
    assert "rs_y\tY\t7985781\tG\n" in t23_only
    assert "rs_mt\tMT\t73\tA\n" in t23_only

    # PR #1849 regression: FTDNA output preserves GRCh38 build metadata so reusing
    # it against a GRCh37 input is rejected by the mixed-build guard.
    g38_a = tmp_path / "g38_a.txt"
    g38_b = tmp_path / "g38_b.txt"
    g38_a.write_text("# build 38\nrs1\t1\t10000\tAG\n", encoding="utf-8")
    g38_b.write_text("# build 38\nrs1\t1\t10000\tAG\n", encoding="utf-8")
    out_ftdna38 = tmp_path / "out_ftdna38"
    rc, _, stderr = merge_cli(
        g38_a,
        g38_b,
        "--formats",
        "ftdna",
        "--output",
        "b38",
        "--no-html",
        "--outdir",
        out_ftdna38,
    )
    assert rc == 0, stderr
    ftdna38_path = out_ftdna38 / "b38_FTDNA.csv"
    assert "# Reference human assembly: GRCh38\n" in ftdna38_path.read_text(
        encoding="utf-8"
    )
    rc, _, stderr = merge_cli(ftdna38_path, a1, "--outdir", tmp_path / "out_mixed")
    assert rc == 1
    assert "different reference genome builds" in stderr


def test_microarray_merge_and_compare_byte_identical_cached_vs_streaming(
    tmp_path, monkeypatch, ram
):
    from wgsextract_cli.core import config
    from wgsextract_cli.core.microarray import revisions
    from wgsextract_cli.core.microarray.raw_compare import compare_raw_files
    from wgsextract_cli.core.microarray.raw_compare_render import (
        render_raw_compare_html,
        render_raw_compare_text,
        write_mismatches_tsv,
    )
    from wgsextract_cli.core.microarray.raw_merge import merge_raw_files
    from wgsextract_cli.core.microarray.raw_merge_render import (
        render_raw_merge_html,
        render_raw_merge_text,
        write_conflicts_tsv,
        write_merged_superkit,
    )

    body_dir = tmp_path / "raw_file_templates" / "body"
    body_dir.mkdir(parents=True)
    for name, offset in (("LDNA_V1", 0), ("Nucleus_V1", 10)):
        (body_dir / f"{name}.txt").write_text(
            "".join(f"rs{i + offset}\t1\t{1000 + i}\n" for i in range(50)),
            encoding="utf-8",
        )
    roots = [str(body_dir.parent)]

    f1 = tmp_path / "kit1.txt"
    f2 = tmp_path / "kit2.txt"
    f1.write_text(
        "# build 37\n"
        "rsid\tchromosome\tposition\tgenotype\n"
        "rs1\t1\t1000\tAG\n"
        "rs2\t1\t2000\tAA\n"
        "rs3\t1\t3000\t--\n"
        "rs_par\t25\t150000\tCT\n"
        "rs_y\t24\t7985781\tG\n",
        encoding="utf-8",
    )
    f2.write_text(
        "# build 37\n"
        "rsid\tchromosome\tposition\tgenotype\n"
        "rs1\t1\t1000\tGA\n"
        "rs2\t1\t2000\tGG\n"
        "rs3\t1\t3000\tCC\n"
        "rs_par\tX\t150000\tCT\n"
        "rs_y\tY\t7985781\tG\n",
        encoding="utf-8",
    )

    revisions.load_catalogue.cache_clear()
    monkeypatch.delitem(config.settings, "memory_limit", raising=False)
    required = revisions.template_cache_required_bytes(
        revisions.selected_template_rows(roots)
    )
    parsed: list[str] = []
    real_rows = revisions.template_rows
    monkeypatch.setattr(
        revisions,
        "template_rows",
        lambda name, path: parsed.append(path) or real_rows(name, path),
    )

    def run_pair(available_bytes: int, label: str) -> dict[str, bytes | dict]:
        ram(available_bytes)
        out = tmp_path / label
        out.mkdir()
        parsed.clear()
        m_summary, m_rows = merge_raw_files(
            [f1, f2], template_roots=roots, merged_on="2026-12-08"
        )
        merge_parses = len(parsed)
        parsed.clear()
        c_summary = compare_raw_files(
            f1, f2, template_roots=roots, compared_on="2026-12-08"
        )
        compare_parses = len(parsed)

        superkit = out / "merged.txt"
        conflicts = out / "conflicts.tsv"
        mismatches = out / "mismatches.tsv"
        write_merged_superkit(superkit, m_summary, m_rows, version="test")
        write_conflicts_tsv(conflicts, m_summary)
        write_mismatches_tsv(mismatches, c_summary)
        return {
            "merge_parses": {"count": merge_parses},
            "compare_parses": {"count": compare_parses},
            "superkit": superkit.read_bytes(),
            "conflicts": conflicts.read_bytes(),
            "merge_html": render_raw_merge_html(m_summary, version="test").encode(),
            "merge_text": render_raw_merge_text(m_summary).encode(),
            "merge_dict": m_summary.to_dict(),
            "mismatches": mismatches.read_bytes(),
            "compare_html": render_raw_compare_html(c_summary, version="test").encode(),
            "compare_text": render_raw_compare_text(c_summary).encode(),
            "compare_dict": c_summary.to_dict(),
        }

    cached = run_pair(required, "cached")
    streamed = run_pair(required - 1, "streamed")
    assert cached["merge_parses"] == {"count": 2}
    assert streamed["merge_parses"] == {"count": 4}
    assert cached["compare_parses"] == {"count": 2}
    assert streamed["compare_parses"] == {"count": 4}
    for key in (
        "superkit",
        "conflicts",
        "merge_html",
        "merge_text",
        "merge_dict",
        "mismatches",
        "compare_html",
        "compare_text",
        "compare_dict",
    ):
        assert cached[key] == streamed[key], key
