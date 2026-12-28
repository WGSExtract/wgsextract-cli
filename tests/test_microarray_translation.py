import gzip
import hashlib
import os
import shutil
import unittest
from pathlib import Path

import pytest

from tests.smoke_utils import REPO_ROOT
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.microarray.templates import (
    convert_to_vendor_format,
    liftover_hg38_to_hg19,
    template_resource_paths,
    template_rows,
)
from wgsextract_cli.core.utils import WGSExtractError


def _chr1_chain_subset(
    chain_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """Extract all real ``chr1`` chains from ``chain_path`` into a shared ``.chain.gz``.

    ``pyliftover.LiftOver`` indexes chains independently per source contig, so keeping
    every ``chr1`` chain from the real chain file yields identical ``chr1`` liftover
    results (including ambiguity/collision detection) without building interval trees
    for the other ~450 contigs.
    """
    from tests.vep_pgs_helpers import shared_basetemp_cache

    resolved = chain_path.resolve()
    stat = resolved.stat()
    key = hashlib.sha256(
        f"{resolved}\0{stat.st_size}\0{stat.st_mtime_ns}".encode()
    ).hexdigest()[:16]
    cache_dir = (
        shared_basetemp_cache(tmp_path_factory, "microarray-translation-chr1-chain")
        / key
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / "chr1.over.chain.gz"
    ready = cache_dir / ".ready"
    if ready.is_file() and target.is_file():
        return target
    with build_lock(str(cache_dir / "build.lock")):
        if ready.is_file() and target.is_file():
            return target
        raw = resolved.read_bytes()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        normalized = raw.replace(b"\r\n", b"\n")
        selected: list[bytes] = []
        keep = False
        for line in normalized.splitlines(keepends=True):
            if line.startswith(b"chain "):
                parts = line.split(None, 3)
                keep = len(parts) >= 3 and parts[2] == b"chr1"
            if keep:
                selected.append(line)
        if not selected:
            return resolved
        payload = b"".join(selected)
        if not payload.endswith(b"\n"):
            payload += b"\n"
        staged = cache_dir / f".chr1.over.chain.gz.{os.getpid()}.tmp"
        staged.write_bytes(gzip.compress(payload, compresslevel=1))
        os.replace(staged, target)
        ready_tmp = cache_dir / f".ready.{os.getpid()}.tmp"
        ready_tmp.write_bytes(b"ok\n")
        os.replace(ready_tmp, ready)
    return target


def _extract_last_template_rows(
    fmt_name: str, body: Path, ids: set[str], scratch: Path
) -> dict[str, tuple[str, ...]]:
    """Extract the last matching template row for each ID in ``ids``.

    Fast-scans only a verified canonical uncompressed TSV body containing no quotes
    or commas, verifying that no later occurrence of any requested ID appears
    anywhere in the file, and parses matched lines through ``template_rows``.
    All other inputs delegate to the full ``template_rows`` comprehension.
    """
    raw = body.read_bytes()
    if (
        raw[:2] != b"\x1f\x8b"
        and not raw.startswith(b"#base\t")
        and b'"' not in raw
        and b"," not in raw
    ):
        matched_lines: list[bytes] = []
        for rsid in sorted(ids):
            token = rsid.encode("ascii")
            needle = token + b"\t"
            pos = raw.rfind(b"\n" + needle)
            if pos != -1:
                start = pos + 1
            elif raw.startswith(needle):
                start = 0
            else:
                break
            if raw.rfind(token) != start:
                break
            end = raw.find(b"\n", start)
            line = raw[start:] if end == -1 else raw[start:end]
            matched_lines.append(line.rstrip(b"\r"))
        if len(matched_lines) == len(ids):
            subset = scratch / f".{fmt_name}_subset.txt"
            subset.write_bytes(b"\n".join(matched_lines) + b"\n")
            parsed = {
                row[0]: row
                for row in template_rows(fmt_name, str(subset))
                if row[0] in ids
            }
            if set(parsed) == ids:
                return parsed
    return {row[0]: row for row in template_rows(fmt_name, str(body)) if row[0] in ids}


@pytest.mark.real_config
class TestMicroarrayTranslation(unittest.TestCase):
    """
    Focused test for the translation logic from hg38 to hg19.
    Verifies coordinate shifts and chromosome normalization.
    """

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
        self.test_dir = str(tmp_path)
        self._tmp_path_factory = tmp_path_factory
        # Liftover needs a real chain file and vendor formatting needs the
        # raw_file_templates: use the configured reference library when it has
        # them, else the repo-local reference/ directory.
        roots = [Path(settings.get("reference_library") or REPO_ROOT / "reference")]
        roots.append(REPO_ROOT / "reference")

        def first_root(*names: str) -> Path:
            return next(
                (r for r in roots if any((r / n).exists() for n in names)), roots[-1]
            )

        self.chain_file = str(
            first_root("hg38ToHg19.over.chain.gz") / "hg38ToHg19.over.chain.gz"
        )
        self.templates_dir = str(
            first_root("microarray/raw_file_templates", "raw_file_templates")
        )

    def test_hg38_to_hg19_coordinate_shift(self) -> None:
        """
        Verify that specific hg38 coordinates are shifted to correct hg19 positions.
        """
        if not os.path.exists(self.chain_file):
            self.skipTest(
                f"Liftover chain file not found at {self.chain_file}. Skipping translation verification."
            )

        # Create a mock hg38 CombinedKit.txt
        # Format: ID, CHROM, POS, RESULT
        # rs3094315: hg38=817186 -> hg19=752566
        # rs12124819: hg38=841166 -> hg19=776546
        input_txt = os.path.join(self.test_dir, "input_hg38.txt")
        with open(input_txt, "w", encoding="utf-8") as f:
            f.write("rs3094315\t1\t817186\tAG\n")
            f.write("rs12124819\t1\t841166\tAA\n")
            f.write("mt_test\tMT\t100\tCC\n")

        output_txt = os.path.join(self.test_dir, "output_hg19.txt")

        # Run liftover against a per-test copy of the cached chr1 .chain.gz subset.
        cached_chain = _chr1_chain_subset(Path(self.chain_file), self._tmp_path_factory)
        local_chain = Path(self.test_dir) / cached_chain.name
        shutil.copy2(cached_chain, local_chain)
        liftover_hg38_to_hg19(input_txt, output_txt, str(local_chain))

        # Verify results
        with open(output_txt, encoding="utf-8") as f:
            lines = [line.strip().split("\t") for line in f if not line.startswith("#")]

        results = {line[0]: line for line in lines}

        self.assertIn("rs3094315", results)
        self.assertEqual(
            results["rs3094315"][2], "752566", "hg19 coordinate mismatch for rs3094315"
        )
        self.assertEqual(
            results["rs3094315"][1], "1", "Chromosome normalization failed"
        )

        self.assertIn("rs12124819", results)
        self.assertEqual(
            results["rs12124819"][2],
            "776546",
            "hg19 coordinate mismatch for rs12124819",
        )

        self.assertIn("mt_test", results)
        self.assertEqual(
            results["mt_test"][1], "MT", "Mito chromosome normalization failed"
        )

    def test_vendor_formatting_preservation(self) -> None:
        """
        Verify that genotypes and RSIDs are preserved when converting to vendor format.
        """
        # Templates root resolution (matching microarray.templates logic)
        templates_root = self.templates_dir
        if os.path.isdir(
            os.path.join(templates_root, "microarray", "raw_file_templates")
        ):
            templates_root = os.path.join(templates_root, "microarray")

        if not os.path.exists(os.path.join(templates_root, "raw_file_templates")):
            self.skipTest(
                f"Microarray templates not found in {templates_root}. Skipping vendor format check."
            )

        # Create a mock hg19 CombinedKit.txt (what liftover produces)
        input_hg19 = os.path.join(self.test_dir, "kit_hg19.txt")
        with open(input_hg19, "w", encoding="utf-8") as f:
            f.write("rs3094315\t1\t752566\tAG\n")
            f.write("rs3131972\t1\t752721\tGG\n")

        _, body, *_ = template_resource_paths(templates_root, "23andMe_V3")
        ids = {"rs3094315", "rs3131972"}
        # Match the assertion's last-row-wins behaviour for repeated IDs.
        rows = _extract_last_template_rows(
            "23andMe_V3", Path(body), ids, Path(self.test_dir)
        )
        sample_templates = Path(self.test_dir) / "raw_file_templates"
        sample_body = sample_templates / "body" / "23andMe_V3.txt"
        sample_body.parent.mkdir(parents=True)
        sample_body.write_text(
            "".join("\t".join(row) + "\n" for row in rows.values()), encoding="utf-8"
        )

        out_23andme = os.path.join(self.test_dir, "23andme_v3.txt")

        # Run formatting
        convert_to_vendor_format(
            "23andMe_V3", input_hg19, out_23andme, sample_templates
        )

        # Verify content
        with open(out_23andme, encoding="utf-8") as f:
            lines = f.readlines()

        data = [line.strip().split("\t") for line in lines if not line.startswith("#")]
        results = {line[0]: line for line in data}

        self.assertIn("rs3094315", results)
        self.assertEqual(
            results["rs3094315"][3], "AG", "Genotype lost in vendor conversion"
        )
        self.assertEqual(
            results["rs3094315"][2], "752566", "Position mismatch in vendor output"
        )

        self.assertIn("rs3131972", results)
        self.assertEqual(
            results["rs3131972"][3], "GG", "Genotype lost in vendor conversion"
        )

    def test_vendor_formatting_finds_templates_from_reference_genomes_dir(self) -> None:
        """Ensure vendor templates are found when the FASTA lives under genomes/."""
        ref_root = os.path.join(self.test_dir, "reference")
        genomes_dir = os.path.join(ref_root, "genomes")
        templates_root = os.path.join(ref_root, "microarray", "raw_file_templates")
        os.makedirs(genomes_dir, exist_ok=True)
        os.makedirs(os.path.join(templates_root, "head"), exist_ok=True)
        os.makedirs(os.path.join(templates_root, "body"), exist_ok=True)

        with open(
            os.path.join(templates_root, "head", "23andMe_V5.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write("# rsid\tchromosome\tposition\tgenotype\n")
        with open(
            os.path.join(templates_root, "body", "23andMe_V5_1.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write("rs3094315\t1\t752566\n")
        with open(
            os.path.join(templates_root, "body", "23andMe_V5_2.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write("rs3131972\t1\t752721\n")

        input_hg19 = os.path.join(self.test_dir, "kit_hg19.txt")
        with open(input_hg19, "w", encoding="utf-8") as f:
            f.write("rs3094315\t1\t752566\tAG\n")
            f.write("rs3131972\t1\t752721\tGG\n")

        out_23andme = os.path.join(self.test_dir, "23andme_v5.txt")

        convert_to_vendor_format(
            "23andMe_V5",
            input_hg19,
            out_23andme,
            genomes_dir,
        )

        with open(out_23andme, encoding="utf-8") as f:
            lines = [line.strip() for line in f if not line.startswith("#")]

        self.assertEqual(len(lines), 2)
        self.assertIn("rs3094315\t1\t752566\tAG", lines)
        self.assertIn("rs3131972\t1\t752721\tGG", lines)

    def test_vendor_formatting_errors_when_templates_are_missing(self) -> None:
        """When templates_dir is empty/None or missing, fail without output."""
        input_hg19 = os.path.join(self.test_dir, "kit_hg19.txt")
        with open(input_hg19, "w", encoding="utf-8") as f:
            f.write("rs3094315\t1\t752566\tAG\n")

        for i, templates_dir in enumerate(
            (None, "", os.path.join(self.test_dir, "nonexistent"))
        ):
            out_path = os.path.join(self.test_dir, f"out_{i}.txt")
            with self.assertRaisesRegex(
                WGSExtractError, "Microarray templates not found"
            ):
                convert_to_vendor_format(
                    "23andMe_V5",
                    input_hg19,
                    out_path,
                    templates_dir,
                )
            self.assertFalse(os.path.exists(out_path))

    def test_vendor_formatting_errors_when_body_template_is_missing(self) -> None:
        """A partial template set should fail instead of creating empty parts."""
        templates_root = os.path.join(self.test_dir, "raw_file_templates")
        os.makedirs(os.path.join(templates_root, "head"), exist_ok=True)
        os.makedirs(os.path.join(templates_root, "body"), exist_ok=True)

        input_hg19 = os.path.join(self.test_dir, "kit_hg19.txt")
        with open(input_hg19, "w", encoding="utf-8") as f:
            f.write("rs3094315\t1\t752566\tAG\n")

        out_path = os.path.join(self.test_dir, "out_missing_body.txt")
        with self.assertRaisesRegex(WGSExtractError, "Template body not found"):
            convert_to_vendor_format("23andMe_V5", input_hg19, out_path, self.test_dir)

        self.assertFalse(os.path.exists(out_path))

    def test_partial_template_root_does_not_mask_complete_later_root(self) -> None:
        """A partial nearby template tree should not hide a complete later root."""
        partial_root = os.path.join(self.test_dir, "near", "raw_file_templates")
        complete_root = os.path.join(self.test_dir, "far", "raw_file_templates")
        os.makedirs(os.path.join(partial_root, "head"), exist_ok=True)
        os.makedirs(os.path.join(partial_root, "body"), exist_ok=True)
        os.makedirs(os.path.join(complete_root, "head"), exist_ok=True)
        os.makedirs(os.path.join(complete_root, "body"), exist_ok=True)

        with open(
            os.path.join(complete_root, "head", "23andMe_V5.txt"), "w", encoding="utf-8"
        ) as f:
            f.write("# rsid\tchromosome\tposition\tgenotype\n")
        with open(
            os.path.join(complete_root, "body", "23andMe_V5_1.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write("rs3094315\t1\t752566\n")
        with open(
            os.path.join(complete_root, "body", "23andMe_V5_2.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write("rs3131972\t1\t752721\n")

        input_hg19 = os.path.join(self.test_dir, "kit_hg19.txt")
        with open(input_hg19, "w", encoding="utf-8") as f:
            f.write("rs3094315\t1\t752566\tAG\n")
            f.write("rs3131972\t1\t752721\tGG\n")

        out_path = os.path.join(self.test_dir, "out_v5.txt")
        convert_to_vendor_format(
            "23andMe_V5",
            input_hg19,
            out_path,
            [os.path.dirname(partial_root), os.path.dirname(complete_root)],
        )

        with open(out_path, encoding="utf-8") as f:
            lines = [line.strip() for line in f if not line.startswith("#")]

        self.assertEqual(
            lines,
            [
                "rs3094315\t1\t752566\tAG",
                "rs3131972\t1\t752721\tGG",
            ],
        )

    def test_ftdna_v1_matches_by_rsid_and_keeps_build36_positions(self) -> None:
        """FTDNA V1 (Affymetrix) templates use NCBI36 positions, unlike the
        hg19 CombinedKit, so calls are matched by rsID."""
        root = os.path.join(self.test_dir, "raw_file_templates")
        os.makedirs(os.path.join(root, "head"))
        os.makedirs(os.path.join(root, "body"))
        with open(
            os.path.join(root, "head", "FTDNA_V1_Affy.csv"),
            "w",
            encoding="utf-8",
            newline="",
        ) as f:
            f.write("RSID,CHROMOSOME,POSITION,RESULT\r\n")
        with open(
            os.path.join(root, "body", "FTDNA_V1_Affy.csv"),
            "w",
            encoding="utf-8",
            newline="",
        ) as f:
            f.write("rs3094315,1,742429,\r\nrs12184325,1,743968,\r\n")

        kit = os.path.join(self.test_dir, "kit_hg19.txt")
        with open(kit, "w", encoding="utf-8") as f:
            f.write("rs3094315\t1\t752566\tAG\n")
            f.write("rs_other\t1\t743968\tTT\n")  # V1's position, other SNP

        out_path = os.path.join(self.test_dir, "ftdna_v1.csv")
        convert_to_vendor_format("FTDNA_V1_Affy", kit, out_path, self.test_dir)
        with open(out_path, encoding="utf-8", newline="") as f:
            self.assertEqual(
                f.read(),
                "RSID,CHROMOSOME,POSITION,RESULT\r\n"
                "rs3094315,1,742429,AG\r\n"
                "rs12184325,1,743968,--\r\n",
            )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
