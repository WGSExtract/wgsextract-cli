"""What a file in a lab result folder is: its role (reads, alignment, variants,
microarray raw data, sequence), whether the lab or WGS Extract made it, and the
indexes that belong beside it. Classification reads at most a small prefix of
a file, so scanning a large tree stays quick."""

from __future__ import annotations

import gzip
import re
import zipfile
import zlib
from pathlib import Path
from typing import BinaryIO, Literal

from wgsextract_cli.core.artifact_facts import _gzip_reader
from wgsextract_cli.core.genome_library import (
    ALIGNMENT_SUFFIXES,
    FASTQ_SUFFIXES,
    GENOME_CONFIG_NAME,
    VCF_SUFFIXES,
)
from wgsextract_cli.core.online_only import local_reads_only, may_read
from wgsextract_cli.core.paths import dataless_read_refused, is_cloud_offline_path

Role = Literal["fastq", "alignment", "vcf", "microarray", "fasta", "other"]
Origin = Literal["lab", "generated"]
LayoutMode = Literal["auto", "single-tester", "multi-tester", "subfolders-per-tester"]
OriginMode = Literal["auto", "top-lab-subfolders-generated", "mixed"]
# The order files are listed in: reads, alignments, variants and raw data first.
ROLES: tuple[Role, ...] = ("fastq", "alignment", "vcf", "microarray", "fasta", "other")
MAIN_ROLES = frozenset(ROLES[:-1])
LAYOUT_MODES: tuple[LayoutMode, ...] = (
    "auto",
    "single-tester",
    "multi-tester",
    "subfolders-per-tester",
)
ORIGIN_MODES: tuple[OriginMode, ...] = (
    "auto",
    "top-lab-subfolders-generated",
    "mixed",
)

_FASTQ = (*FASTQ_SUFFIXES, ".fastq.bz2", ".fq.bz2", ".fastq.ora")
GVCF_SUFFIXES = (".g.vcf", ".g.vcf.gz", ".g.vcf.bgz", ".gvcf", ".gvcf.gz", ".gvcf.bgz")
_VCF = (*VCF_SUFFIXES, *GVCF_SUFFIXES, ".bcf")
_FASTA = (
    ".fa",
    ".fasta",
    ".fna",
    ".cfa",
    ".bfa",
    ".hfna",
    ".fa.gz",
    ".fasta.gz",
    ".fna.gz",
    ".cfa.gz",
    ".cfa.bgz",
    ".bfa.gz",
    ".bfa.bgz",
    ".hfna.gz",
    ".hfna.bgz",
)
_MICROARRAY_CANDIDATES = (".txt", ".csv", ".tsv", ".zip", ".txt.gz", ".csv.gz", ".gz")
INDEX_SUFFIXES = (".bai", ".crai", ".csi", ".tbi", ".fai", ".gzi")
# Files this program keeps in a folder: never catalogued as results.
BOOKKEEPING = frozenset({GENOME_CONFIG_NAME, "wgsextract.sample.toml"})
OS_METADATA = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})

# Folders WGS Extract writes its outputs to: wgse/, WGSEv6/, WGSEv4_MacOS/, WGSE_Ubuntu/, Stats/.
_GENERATED_DIR = re.compile(r"^(?:wgse(?:[_v][\w.-]*)?|stats)$", re.IGNORECASE)
# Name endings of files WGS Extract (any version) writes beside its outputs.
_GENERATED_NAME = re.compile(
    r"_(CombinedKit|AllSNPs|All_SNPs|23andMe_V\d+|Ancestry(?:DNA)?_V\d+|FTDNA_V\d+|"
    r"MyHeritage_V\d+|LDNA_V\d+|LivingDNA_V\d+|idxstats|header|wescvg|bincvg|"
    r"coverage|binstats|wesstats|stats|VarQC|markdup|fastqc|flagstat|mtdna|"
    r"chrM|chrMT|chrY|chrX|Yonly|Monly|Xonly|unmapped|subset|sorted|bgzf|\d+%)"
    r"(\.|_|$)|\.wgse_info\.json$|\.result\.json$|"
    # Older WGS Extract versions named their outputs after themselves: x_WGSEv4_Comb.txt.
    r"_WGSEv\d+\w*?_",
    re.IGNORECASE,
)
_SNIFF_BYTES = 64 << 10
_COMMENT = re.compile(r"^\s*#")
_LABELS = re.compile(r'^"?(#\s*)?(rsid|snp|snp name|name|marker)"?[\t,]', re.I)
_MARKER_ROW = re.compile(
    r'^"?[A-Za-z]*[-_]?\w*\d\w*"?[\t,]"?(chr)?(\d{1,2}|X|Y|XY|MT?|PAR)"?[\t,]"?\d+',
    re.IGNORECASE,
)
# A BED or depth table starts with a chromosome, not a marker ID.
_CHROM_FIRST = re.compile(r'^"?(chr)?(\d{1,2}|X|Y|MT?)"?[\t,]', re.IGNORECASE)
_VENDORS = (
    ("23andMe", re.compile(r"23andMe", re.I)),
    ("AncestryDNA", re.compile(r"AncestryDNA", re.I)),
    ("MyHeritage", re.compile(r"MyHeritage", re.I)),
    ("Living DNA", re.compile(r"Living\s?DNA", re.I)),
    ("FamilyTreeDNA", re.compile(r"Family\s?Tree\s?DNA|FTDNA", re.I)),
)


def _ends(name: str, suffixes: tuple[str, ...]) -> bool:
    return name.lower().endswith(suffixes)


def is_index(path: Path) -> bool:
    return _ends(path.name, INDEX_SUFFIXES)


def is_hidden(path: Path) -> bool:
    return path.name.startswith((".", "~$")) or path.name in OS_METADATA


def suffix_role(name: str) -> Role | None:
    """The role a file name alone settles, or None when only its contents can
    tell (a .txt, .csv or .zip may be microarray raw data or anything else)."""
    if _ends(name, ALIGNMENT_SUFFIXES + (".sam",)):
        return "alignment"
    if _ends(name, _FASTQ):
        return "fastq"
    if _ends(name, _VCF):
        return "vcf"
    if _ends(name, _FASTA):
        return "fasta"
    return None


@local_reads_only()
def classify(path: Path) -> tuple[Role, bool]:
    """The file's role and whether it is an archive (a lab's zipped BAM or VCF
    download, which tools cannot read until it is unpacked)."""
    role = suffix_role(path.name)
    if role is not None:
        return role, False
    if not needs_contents(path.name) or not may_read(path):
        return "other", False
    try:
        with path.open("rb") as stream:
            return classify_stream(stream, path.name)
    except OSError as error:
        if dataless_read_refused(error):
            raise
        return "other", False


def needs_contents(name: str) -> bool:
    """Whether only a file's contents can tell its role (see ``suffix_role``)."""
    return suffix_role(name) is None and _ends(name, _MICROARRAY_CANDIDATES)


def classify_stream(stream: BinaryIO, name: str) -> tuple[Role, bool]:
    """Like ``classify``, reading the already-open file named ``name``."""
    role = suffix_role(name)
    if role is not None:
        return role, False
    if not _ends(name, _MICROARRAY_CANDIDATES):
        return "other", False
    member = _zip_member_stream(stream, name)
    if member is not None:
        inner = suffix_role(member)
        if inner in ("alignment", "vcf", "fastq"):
            return inner, True
    vendor = microarray_vendor_stream(stream, name)
    return ("microarray" if vendor is not None else "other"), False


def _propagate_dataless_zip_read(error: BaseException) -> None:
    # zipfile may turn an OSError reading the central directory into BadZipFile.
    original = error.__context__ if isinstance(error, zipfile.BadZipFile) else error
    if original is not None and dataless_read_refused(original):
        raise original from None


def _zip_member_stream(stream: BinaryIO, name: str) -> str | None:
    """The one data file a ZIP holds (an index beside it aside), else None."""
    if not name.lower().endswith(".zip"):
        return None
    try:
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            names = [
                info.filename
                for info in archive.infolist()
                if not info.is_dir()
                and not Path(info.filename).name.startswith(".")
                and "__MACOSX" not in info.filename
                and not _ends(info.filename, INDEX_SUFFIXES)
            ]
    except (OSError, zipfile.BadZipFile, RuntimeError) as error:
        _propagate_dataless_zip_read(error)
        return None
    return names[0] if len(names) == 1 else None


def _prefix_from_stream(stream: BinaryIO, name: str) -> str:
    """The first few kilobytes of an already-open plain, gzipped or single-file-ZIP text file."""
    try:
        member = _zip_member_stream(stream, name)
        if member is not None:
            stream.seek(0)
            with zipfile.ZipFile(stream) as archive, archive.open(member) as inner:
                data = inner.read(_SNIFF_BYTES + 1)
            if member.lower().endswith(".gz"):
                return ""
        else:
            stream.seek(0)
            data = stream.read(_SNIFF_BYTES + 1)
            if data[:2] == b"\x1f\x8b":
                stream.seek(0)
                with _gzip_reader(stream, _SNIFF_BYTES + 1) as unzipped:
                    data = unzipped.read(_SNIFF_BYTES + 1)
    except (
        OSError,
        EOFError,
        zipfile.BadZipFile,
        gzip.BadGzipFile,
        zlib.error,
        RuntimeError,
    ) as error:
        _propagate_dataless_zip_read(error)
        return ""
    truncated = len(data) > _SNIFF_BYTES
    data = data[:_SNIFF_BYTES]
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16", "replace")
    else:
        text = data.decode("utf-8", "replace").lstrip("\ufeff")
    if truncated and not text.endswith(("\n", "\r")):
        text = "\n".join(text.splitlines()[:-1])
    return text


def _prefix(path: Path) -> str:
    """The first few kilobytes of a plain, gzipped or single-file-ZIP text file."""
    if is_cloud_offline_path(path):
        return ""
    try:
        with path.open("rb") as stream:
            return _prefix_from_stream(stream, path.name)
    except OSError as error:
        if dataless_read_refused(error):
            raise
        return ""


def _vendor_from_prefix(prefix: str) -> str | None:
    lines = prefix.splitlines()
    comments = [line for line in lines if _COMMENT.match(line)]
    body = [line for line in lines if line.strip() and not _COMMENT.match(line)]
    if body and _LABELS.match(body[0]):
        comments.append(body.pop(0))
    rows = body[:20]
    markers = sum(
        bool(_MARKER_ROW.match(r)) and not _CHROM_FIRST.match(r) for r in rows
    )
    if len(rows) < 3 or markers < len(rows) * 0.8:
        return None
    text = "\n".join(comments)
    return next((name for name, cue in _VENDORS if cue.search(text)), "")


def microarray_vendor_stream(stream: BinaryIO, name: str) -> str | None:
    """The vendor of an already-open microarray raw-data export."""
    return _vendor_from_prefix(_prefix_from_stream(stream, name))


def microarray_vendor(path: Path) -> str | None:
    """The vendor of a microarray raw-data export ('' when its header doesn't
    say), or None when the file isn't one: marker rows of ID, chromosome and
    position, optionally after comment lines and a column-label row."""
    if is_cloud_offline_path(path):
        return None
    return _vendor_from_prefix(_prefix(path))


def generated_folder(folder: Path) -> bool:
    """Whether the folder is one WGS Extract writes outputs to."""
    return bool(_GENERATED_DIR.match(folder.name))


def generated_origin(
    path: Path,
    library: Path | None = None,
    *,
    origin_mode: OriginMode = "auto",
    tester_root: Path | None = None,
) -> bool:
    """Whether WGS Extract (or another tool) made the file rather than the lab.

    - ``top-lab-subfolders-generated``: files directly in ``tester_root`` are
      lab originals; files inside any subfolder beneath it are generated.
    - ``auto`` / ``mixed``: files in the My Genomes library, in a known WGSE
      output folder (``wgse/``, ``WGSEv6/``, ``Stats/``, ...), or carrying a
      known WGSE output name pattern are generated; otherwise FASTQ, BAM/CRAM,
      VCF and microarray files default to lab originals.
    """
    if library is not None and path.is_relative_to(library):
        return True
    if origin_mode == "top-lab-subfolders-generated" and tester_root is not None:
        if path.parent == tester_root:
            return False
        if path.is_relative_to(tester_root):
            return True
    if any(_GENERATED_DIR.match(part) for part in path.parent.parts[-3:]):
        return True
    return bool(_GENERATED_NAME.search(path.name))


def indexes_of(path: Path) -> list[Path]:
    """The index files beside ``path`` that belong to it (x.bam.bai and x.bai)."""
    found = []
    for suffix in INDEX_SUFFIXES:
        for candidate in (Path(f"{path}{suffix}"), path.with_suffix(suffix)):
            if candidate != path and candidate not in found and candidate.is_file():
                found.append(candidate)
    return found


_CHRY_TOKEN_RE = re.compile(
    r"(?:^|[._-])(?:chry|yonly|y_only)(?:[._-]|$)", re.IGNORECASE
)
_CHRM_TOKEN_RE = re.compile(
    r"(?:^|[._-])(?:chrm|chrmt|monly|m_only|mtdna)(?:[._-]|$)", re.IGNORECASE
)
_YMT_TOKEN_RE = re.compile(r"(?:^|[._-])(?:ymt|chrymt|y_mt)(?:[._-]|$)", re.IGNORECASE)
_ANNOTATED_TOKEN_RE = re.compile(r"(?:^|[._-])annot(?:ated)?(?:[._-]|$)", re.IGNORECASE)
_MICROARRAY_GENERATED_RE = re.compile(
    r"_(CombinedKit|AllSNPs|All_SNPs|23andMe_V\d+|Ancestry(?:DNA)?_V\d+|"
    r"FTDNA_V\d+|MyHeritage_V\d+|LDNA_V\d+|LivingDNA_V\d+|WGSEv\d+)",
    re.IGNORECASE,
)
_SV_TOKENS = frozenset({"sv", "svs", "pbsv", "sniffles", "delly", "manta"})
_CNV_TOKENS = frozenset({"cnv", "cnvs"})
_SNP_TOKENS = frozenset({"snp", "snps", "snv", "snvs"})
_INDEL_TOKENS = frozenset({"indel", "indels"})


_REF_CODE_BUILD_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:^|[._-])((?:t2t[_-]?)?hg002|thgv\d+|thgyseqp)(?:[._-]|$)", re.I
        ),
        "T2T-HG002",
    ),
    (
        re.compile(
            r"(?:^|[._-])(t2t(?:[_-]?chm13)?|chm13(?:v[\d.]+)?|hs1)(?:[._-]|$)", re.I
        ),
        "CHM13",
    ),
    (
        re.compile(r"(?:^|[._-])(grch38|hg38|hs38dh|hs38|b38)(?:[._-]|$)", re.I),
        "GRCh38",
    ),
    (
        re.compile(r"(?:^|[._-])(grch37|hg19|hs37d5|hs37|b37)(?:[._-]|$)", re.I),
        "GRCh37",
    ),
    (re.compile(r"(?:^|[._-])(ncbi36|hg18|b36)(?:[._-]|$)", re.I), "NCBI36"),
)


def infer_build_from_name(name: str) -> str:
    """Infer major reference build from standard WGSE reference code tokens in a filename."""
    for pat, build in _REF_CODE_BUILD_PATTERNS:
        if pat.search(name):
            return build
    return ""


def classify_subtype(
    path: Path,
    role: str,
    *,
    origin: str = "lab",
    peek: bool = True,
) -> str:
    """Return a fine-grained subtype for a My Genomes file using filename cues
    and, for ambiguous local VCFs, a fast bounded header/record peek.

    Possible return values:
    - VCF: ``vcf_chry_annotated``, ``vcf_chry``, ``vcf_chrm``, ``vcf_cnv``,
      ``vcf_sv``, ``vcf_snp``, ``vcf_indel``, ``vcf_gvcf``, or ``""`` (general).
    - Alignment: ``alignment_chry``, ``alignment_chrm``, or ``""`` (general).
    - FASTA: ``fasta_mtdna``, ``fasta_cfasta``, ``fasta_hfasta``, or ``""``.
    - Microarray: ``microarray_generated`` or ``""`` (lab original).
    """
    name = path.name
    lower = name.lower()

    if role == "microarray":
        if origin == "generated" or _MICROARRAY_GENERATED_RE.search(name):
            return "microarray_generated"
        return ""

    if role == "fasta":
        if lower.endswith((".cfa", ".cfa.gz", ".cfa.bgz")):
            return "fasta_cfasta"
        if lower.endswith((".hfna", ".hfna.gz", ".hfna.bgz")):
            return "fasta_hfasta"
        if _CHRM_TOKEN_RE.search(name) or "rcrs" in lower:
            return "fasta_mtdna"
        return ""

    if role == "alignment":
        if not _YMT_TOKEN_RE.search(name):
            if _CHRY_TOKEN_RE.search(name):
                return "alignment_chry"
            if _CHRM_TOKEN_RE.search(name):
                return "alignment_chrm"
        return ""

    if role != "vcf":
        return ""

    if lower.endswith(GVCF_SUFFIXES):
        return "vcf_gvcf"

    # v4/v5 region-specific & chrY_annotated VCF naming
    if not _YMT_TOKEN_RE.search(name):
        if _CHRY_TOKEN_RE.search(name):
            if _ANNOTATED_TOKEN_RE.search(name):
                return "vcf_chry_annotated"
            return "vcf_chry"
        if _CHRM_TOKEN_RE.search(name):
            return "vcf_chrm"

    tokens = set(re.split(r"[^a-z0-9]+", lower))
    has_cnv = bool(tokens & _CNV_TOKENS)
    has_sv = bool(tokens & _SV_TOKENS)
    has_snp = bool(tokens & _SNP_TOKENS)
    has_indel = bool(tokens & _INDEL_TOKENS)

    if has_cnv and not has_sv:
        return "vcf_cnv"
    if has_sv and not has_cnv:
        return "vcf_sv"
    if has_snp and not has_indel:
        return "vcf_snp"
    if has_indel and not has_snp:
        return "vcf_indel"
    if has_snp and has_indel:
        return ""

    if peek and not lower.endswith(".bcf"):
        return _peek_vcf_subtype(path)
    return ""


def _read_bounded_vcf(path: Path, limit: int = 262_144) -> tuple[str, bool]:
    """Read up to ``limit`` decoded bytes of a plain or gzipped VCF and report
    whether the entire file was read (``complete``)."""
    if is_cloud_offline_path(path):
        return "", False
    try:
        with path.open("rb") as stream:
            head = stream.read(2)
            stream.seek(0)
            if head == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=stream, mode="rb") as unzipped:
                    raw = unzipped.read(limit + 1)
            else:
                raw = stream.read(limit + 1)
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error) as error:
        if isinstance(error, OSError) and dataless_read_refused(error):
            raise
        return "", False
    complete = len(raw) <= limit
    return raw[:limit].decode("utf-8", errors="ignore"), complete


def _peek_vcf_subtype(path: Path) -> str:
    """Quick bounded peek into a local VCF to distinguish gVCF files, or
    SNP-only, InDel-only, CNV-only, SV-only, chrY-only, or chrM-only files
    when the entire VCF fits within the bounded read."""
    if not path.is_file() or is_cloud_offline_path(path) or not may_read(path):
        return ""
    prefix, complete = _read_bounded_vcf(path)
    if not prefix:
        return ""

    chroms: set[str] = set()
    n_records = 0
    n_snp = 0
    n_indel = 0
    n_cnv = 0
    n_sv = 0
    is_gvcf = False

    for line in prefix.splitlines():
        if not line:
            continue
        if line.startswith("##"):
            if "ALT=<ID=NON_REF" in line or "GVCFBlock" in line:
                is_gvcf = True
            continue
        if line.startswith("#"):
            continue
        parts = line.split("\t", 8)
        if len(parts) < 8:
            continue
        chrom, _pos, _vid, ref, alt, _qual, _flt, info = parts[:8]
        n_records += 1
        chrom_norm = chrom.upper().removeprefix("CHR")
        chroms.add(chrom_norm)

        alt_upper = alt.upper()
        if "<NON_REF>" in alt_upper or "<*>" in alt_upper:
            is_gvcf = True
        if "SVTYPE=CNV" in info or "<CNV>" in alt_upper:
            n_cnv += 1
        elif "SVTYPE=" in info or any(
            sym in alt_upper for sym in ("<DEL>", "<DUP>", "<INV>", "<INS>", "<BND>")
        ):
            n_sv += 1
        else:
            alts = [
                a for a in alt.split(",") if a and a != "." and not a.startswith("<")
            ]
            if alts:
                if len(ref) == 1 and all(len(a) == 1 for a in alts):
                    n_snp += 1
                elif any(len(a) != len(ref) for a in alts):
                    n_indel += 1

    if is_gvcf:
        return "vcf_gvcf"
    if not complete or n_records < 3:
        return ""
    if chroms == {"Y"}:
        return "vcf_chry"
    if chroms <= {"M", "MT"}:
        return "vcf_chrm"
    if n_cnv == n_records:
        return "vcf_cnv"
    if n_sv == n_records:
        return "vcf_sv"
    if n_snp == n_records:
        return "vcf_snp"
    if n_indel == n_records:
        return "vcf_indel"
    return ""
