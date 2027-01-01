import hashlib
import re
from collections.abc import Collection, Mapping

from wgsextract_cli.core._header_parsing import sequence_lengths as _sequence_lengths
from wgsextract_cli.core.chromosomes import (
    accession_builds,
    chromosome_accessions,
    named_builds,
)
from wgsextract_cli.core.constants import REFERENCE_MODELS
from wgsextract_cli.core.errors import UsageError
from wgsextract_cli.core.vcf_header import attributes as _vcf_attributes

HG18_BUILD_ALIASES = {"36", "b36", "build36", "hg18", "ncbi36"}
HG37_BUILD_ALIASES = {"37", "hg19", "hg37", "grch37", "hs37", "hs37d5"}
HG38_BUILD_ALIASES = {"38", "hg38", "grch38", "hs38", "hs38dh", "hs38d1", "hs38d1v0"}
T2T_BUILD_ALIASES = {
    "t2t",
    "t2tv20",
    "t2tv2",
    "t2tv2.0",
    "chm13",
    "chm13v2",
    "chm13v2.0",
}
_HG37_EXTRA_MODELS = {
    "hg19p13",
    "hg19p13a",
    "hg19p13n",
    "hg37w",
    "grch37-",
    "grch37p13",
    "hs37-",
    "hs37a",
    "hs37n",
}
_HG38_EXTRA_MODELS = {
    "hg38p12",
    "grch38-",
    "grch38p13",
    "hs38a",
    "thgyseqp",
}
_T2T_EXTRA_MODELS = {
    "t2t chm13",
    "t2t-chm13",
    "t2t-chm13v2.0",
    "t2tv20u",
    "t2tv20a",
    "t2tv11",
    "t2tv10",
    "t2tv09",
    "hppv11",
    "hppv1",
}
T2T_PR1_ALIASES = {"pr1", "t2t pr1", "thg1243v3", "hg01243v3"}
T2T_HG002_ALIASES = {"hg002", "t2t hg002", "thgv27", "thgv20", "hg002xy"}

# Build-name tokens, including catalog variants, in preference order.
BUILD_PATH_TOKENS = {
    "hg38": (
        "hg38",
        "grch38",
        "hs38",
        "hs38dh",
        "hs38a",
        "hs38d1",
        "hs38d1v0",
        "hs38d1a",
        "hs38d1s",
        "hs38d1t",
        "hs38d1c",
        "hs38d1v",
    ),
    "hg19": ("hg19", "hg37", "grch37", "hs37", "hs37d5"),
    "hg18": (
        "hg18",
        "ncbi36",
        "ncbi 36",
        "build36",
        "build 36",
        "build_36",
        "build-36",
    ),
    "t2t": (
        "t2t",
        "chm13",
        "t2tv20",
        "t2tv20u",
        "t2tv20a",
        "t2tv2",
        "t2tv2.0",
        "t2tv11",
        "t2tv10",
        "t2tv09",
        "chm13v2",
        "chm13v2.0",
        "chm13v11y",
        "chm13v1y",
    ),
}

_BUILD_PATH_PATTERNS = {
    build: re.compile(
        r"(?<![a-z0-9])(?:"
        + "|".join(re.escape(token).replace(r"\ ", r"\s+") for token in tokens)
        + r")(?:p[0-9]+)?(?![a-z0-9])",
        re.IGNORECASE,
    )
    for build, tokens in BUILD_PATH_TOKENS.items()
}

# chr1 lengths are distinct per assembly and survive any contig naming scheme.
CHR1_LENGTH_BUILDS = {
    247249719: "hg18",
    249250621: "hg19",
    248956422: "hg38",
    248387328: "t2t",
}
_CHR1_ALL_LENGTH_BUILDS = {
    **CHR1_LENGTH_BUILDS,
    247249719: "hg18",
}

# Authoritative chrY lengths across GRCh37/hg19, GRCh38/hg38, T2T-CHM13v2.0, and hg18.
CHRY_LENGTH_BUILDS = {
    59_373_566: "hg19",
    57_227_415: "hg38",
    62_460_029: "t2t",
    57_772_954: "hg18",
}

_CHR1_NAMES = ("chr1", "1", "CHR1")
_CHRY_NAMES = ("chrY", "Y", "CHRY")
_Y_ACCESSION_RE = re.compile(r"(?:NC_000024|CM000686|NC_060948|CP086569)\.\d+")
_UNKNOWN_SIGNATURE = "0" * 32

BUILD_CHOICES = [
    *sorted(HG38_BUILD_ALIASES),
    "GRCh38",
    "hs38DH",
    *sorted(HG37_BUILD_ALIASES),
    "GRCh37",
    *sorted(T2T_BUILD_ALIASES),
    "T2Tv20",
    "T2Tv2",
    "T2Tv2.0",
    "CHM13",
    "CHM13v2.0",
]


def _build_key(build: str) -> str:
    return build.strip().lower()


def is_hg18_build(build: str) -> bool:
    key = _build_key(build).replace("-", "").replace("_", "").replace(" ", "")
    return key in HG18_BUILD_ALIASES


def is_hg37_build(build: str) -> bool:
    key = _build_key(build)
    return key in HG37_BUILD_ALIASES or key in _HG37_EXTRA_MODELS


def is_hg38_build(build: str, *, exact: bool = False) -> bool:
    key = _build_key(build)
    return (
        key in HG38_BUILD_ALIASES
        or key in _HG38_EXTRA_MODELS
        or (not exact and key.startswith("hs38d1"))
    )


def is_t2t_build(build: str) -> bool:
    key = _build_key(build)
    return key in T2T_BUILD_ALIASES or key in _T2T_EXTRA_MODELS


def canonical_build(build: str | None, *, exact: bool = False) -> str | None:
    """Map a build alias to "hg18", "hg19", "hg38" or "t2t"; exact skips prefix matching."""
    if not build:
        return None
    if is_hg18_build(build):
        return "hg18"
    if is_hg37_build(build):
        return "hg19"
    if is_hg38_build(build, exact=exact):
        return "hg38"
    if is_t2t_build(build):
        return "t2t"
    return None


def normalize_build(build: str | None, *, exact: bool = False) -> str | None:
    """Map a build alias to "hg19", "hg38", "t2t", or "hg18"."""
    if not build:
        return None
    canon = canonical_build(build, exact=exact)
    if canon is not None:
        return canon
    if is_hg18_build(build):
        return "hg18"
    return None


def display_build(build: str | None) -> str | None:
    """User-facing Major Build name: NCBI36, GRCh37, GRCh38, T2T CHM13, T2T HG002, or T2T PR1.

    Each Major Build (36, 37, 38, CHM13, HG002, PR1) corresponds to distinct primary
    chromosome lengths.
    """
    if not build:
        return None
    key = _build_key(build)
    if key in T2T_PR1_ALIASES:
        return "T2T PR1"
    if key in T2T_HG002_ALIASES:
        return "T2T HG002"
    canonical = canonical_build(build)
    if canonical == "hg18":
        return "NCBI36"
    if canonical == "hg19":
        return "GRCh37"
    if canonical == "hg38":
        return "GRCh38"
    if canonical == "t2t":
        return "T2T CHM13"
    return build


def major_build_name(build: str | None) -> str | None:
    """User-facing coordinate major build: Build 36, Build 37, Build 38, or T2T build.

    Never uses reference-model prefixes (GRCh/HG/NCBI) as major build labels.
    """
    if not build:
        return None
    key = _build_key(build)
    if key in T2T_PR1_ALIASES:
        return "T2T PR1"
    if key in T2T_HG002_ALIASES:
        return "T2T HG002"
    canonical = canonical_build(build)
    if canonical == "hg18":
        return "Build 36"
    if canonical == "hg19":
        return "Build 37"
    if canonical == "hg38":
        return "Build 38"
    if canonical == "t2t":
        return "T2T CHM13"
    return build


def compact_build(build: str | None) -> str | None:
    """Short Major Build token for Build columns: 36, 37, 38, or T1, T2 and T3 for
    T2T-CHM13 (aka T2T-HS1), T2T-HG002 and T2T-PR1. hg19 (the
    Yoruba mitochondrion) is a 37 model, not a Major Build of its own."""
    shown = display_build(build)
    if shown is None:
        return None
    return {
        "NCBI36": "36",
        "GRCh37": "37",
        "GRCh38": "38",
        "T2T CHM13": "T1",
        "T2T HG002": "T2",
        "T2T PR1": "T3",
    }.get(shown, shown)


def ploidy_preset(build: str | None) -> str | None:
    """bcftools' predefined ploidy for ``build``: "GRCh37" or "GRCh38". None
    for T2T, whose PARs aren't GRCh38's, and for unrecognised builds."""
    if build and is_hg37_build(build):
        return "GRCh37"
    if build and is_hg38_build(build):
        return "GRCh38"
    return None


def build_from_path(path: str) -> str | None:
    """Recognize build tokens in a name or metadata text.

    Filesystem callers must pass the file or reference folder's own name,
    not its ancestors. Metadata callers may pass descriptions or header values.
    """
    for build, pattern in _BUILD_PATH_PATTERNS.items():
        if pattern.search(path):
            return build
    return None


def reference_header_name(value: str) -> str:
    """The part of a VCF ``##reference=`` value that can name a build: a path
    or URL's file name alone, as tools write the reference's full path and a
    folder name (a project called chm13) says nothing about the file."""
    value = value.strip().strip('<>"')
    if "/" in value or "\\" in value:
        value = re.split(r"[/\\]", value.split("?")[0].rstrip("/\\"))[-1]
    return value


def build_from_reference_header(value: str) -> str | None:
    return build_from_path(reference_header_name(value))


def vcf_accession_builds(header: str) -> set[str]:
    """The builds named by the accessions a VCF header's ##contig lines declare,
    which need no lengths to identify them, and by any lengths beside them."""
    prefix = "##contig=<"
    lengths = {}
    for line in header.splitlines():
        if line.startswith(prefix) and line.endswith(">"):
            fields = _vcf_attributes(line[len(prefix) : -1])
            length = fields.get("length", "").strip('"')
            lengths[fields.get("ID", "").strip('"')] = (
                int(length) if length.isdecimal() else 0
            )
    return named_builds(lengths)


def build_from_chr1_length(contig_lengths: Mapping[str, int]) -> str | None:
    """Identify the human assembly from the chr1 length of a sequence dictionary,
    or without chr1 from the one assembly its accessions name."""
    for name in (*_CHR1_NAMES, *chromosome_accessions("1")):
        if name in contig_lengths:
            return CHR1_LENGTH_BUILDS.get(contig_lengths[name])
    return _accession_build(contig_lengths)


def _accession_build(contig_lengths: Mapping[str, int]) -> str | None:
    named = named_builds(contig_lengths)
    return named.pop() if len(named) == 1 else None


def _chr1_builds(contig_lengths: Mapping[str, int]) -> set[str]:
    found: set[str] = set()
    for name in (*_CHR1_NAMES, *chromosome_accessions("1")):
        if name in contig_lengths and (
            build := _CHR1_ALL_LENGTH_BUILDS.get(contig_lengths[name])
        ):
            found.add(build)
    return found


def _chr1_build_all(contig_lengths: Mapping[str, int]) -> str | None:
    found = _chr1_builds(contig_lengths)
    return next(iter(found)) if len(found) == 1 else None


def _chry_builds(
    contig_lengths: Mapping[str, int], *, chromosome: str | None = None
) -> set[str]:
    if chromosome is not None:
        build = CHRY_LENGTH_BUILDS.get(contig_lengths.get(chromosome, 0))
        return {build} if build is not None else set()
    found: set[str] = set()
    for name in _CHRY_NAMES:
        if name in contig_lengths and (
            build := CHRY_LENGTH_BUILDS.get(contig_lengths[name])
        ):
            found.add(build)
    if found:
        return found
    for name, length in contig_lengths.items():
        if _Y_ACCESSION_RE.fullmatch(name) and (
            build := CHRY_LENGTH_BUILDS.get(length)
        ):
            found.add(build)
    return found


def contig_build_conflict(contig_lengths: Mapping[str, int]) -> tuple[str, str] | None:
    """Return ``(first_build, second_build)`` when chr1, chrY (or alias
    spellings) and the contigs' accessions disagree, else None."""
    c1_builds = _chr1_builds(contig_lengths)
    if len(c1_builds) > 1:
        first, second = sorted(c1_builds)[:2]
        return first, second
    chr1_build = next(iter(c1_builds), None)
    y_builds = _chry_builds(contig_lengths)
    if len(y_builds) > 1:
        first, second = sorted(y_builds)[:2]
        return first, second
    chry_build = next(iter(y_builds), None)
    if chr1_build is not None and chry_build is not None and chr1_build != chry_build:
        return chr1_build, chry_build
    named = named_builds(contig_lengths) | c1_builds | y_builds
    if len(named) > 1:
        first, second = sorted(named)[:2]
        return first, second
    return None


def has_contig_build_conflict(contig_lengths: Mapping[str, int]) -> bool:
    """Whether the contigs in ``contig_lengths`` point to different builds."""
    return contig_build_conflict(contig_lengths) is not None


def refuse_mixed_builds(contig_lengths: Mapping[str, int], source: str) -> None:
    """Refuse an input whose contigs point to different builds: no one build's
    coordinates fit all of them, so ``--build`` can't settle it either."""
    if conflict := contig_build_conflict(contig_lengths):
        raise UsageError(
            f"{source} has inconsistent contigs "
            f"(they indicate both {conflict[0]} and {conflict[1]})."
        )


def refuse_mixed_accessions(contig_lengths: Mapping[str, int], source: str) -> None:
    """``refuse_mixed_builds`` where an accession is among the names. Ordinary
    names may mix lengths: CHM13v11Y, a library reference, has GRCh38's chrY."""
    if accession_builds(contig_lengths):
        refuse_mixed_builds(contig_lengths, source)


def build_from_chry_length(
    contig_lengths: Mapping[str, int],
    *,
    chromosome: str | None = None,
    allowed: Collection[str] | None = None,
) -> str | None:
    """Identify the human assembly from an exact chrY length that chr1 (if any) agrees with."""
    if has_contig_build_conflict(contig_lengths):
        return None
    y_builds = _chry_builds(contig_lengths, chromosome=chromosome)
    if len(y_builds) != 1:
        return None
    build = next(iter(y_builds))
    chr1_build = _chr1_build_all(contig_lengths)
    if chr1_build is not None and chr1_build != build:
        return None
    if allowed is not None and build not in allowed:
        return None
    return build


def build_from_contig_lengths(
    contig_lengths: Mapping[str, int],
    *,
    allowed: Collection[str] | None = None,
    include_hg18: bool = True,
) -> str | None:
    """Identify the assembly from chr1 / chrY contig lengths, requiring agreement
    when both exist, or without either from the contigs' accessions."""
    if not contig_lengths:
        return None
    if contig_build_conflict(contig_lengths) is not None:
        return None
    chr1_build = _chr1_build_all(contig_lengths)
    y_builds = _chry_builds(contig_lengths)
    chry_build = next(iter(y_builds), None) if len(y_builds) == 1 else None
    build = chr1_build or chry_build or _accession_build(contig_lengths)
    if build is None:
        return None
    if not include_hg18 and build == "hg18":
        return None
    if allowed is not None and build not in allowed:
        return None
    return build


def _signature_of_lengths(contig_lengths: Mapping[str, int]) -> str | None:
    if not contig_lengths:
        return None
    bamsq_header = {
        name.upper(): str(length) for name, length in contig_lengths.items() if name
    }
    if not bamsq_header:
        return None
    pseudo_header = "".join(
        f"SN:{key}\tLN:{bamsq_header[key]}\n" for key in sorted(bamsq_header)
    )
    return hashlib.md5(pseudo_header.encode()).hexdigest()


def _build_from_signature(signature: str | None) -> str | None:
    if not signature or signature == _UNKNOWN_SIGNATURE:
        return None
    model = REFERENCE_MODELS.get(signature)
    if not model:
        return None
    return normalize_build(model[0]) or model[0]


def build_from_header_metadata(header: str) -> str | None:
    """Recognise a single unambiguous build from BAM/CRAM @SQ AS/UR or VCF header metadata."""
    if not header:
        return None
    # An accession is exact; the text below may only name a file or folder.
    if named := vcf_accession_builds(header):
        return next(iter(named)) if len(named) == 1 else None
    found: set[str] = set()
    for line in header.splitlines():
        if line.startswith("@SQ"):
            for part in line.split("\t")[1:]:
                if part.startswith("AS:"):
                    value = part[3:].strip()
                    if build := normalize_build(value) or build_from_path(value):
                        found.add(build)
                elif part.startswith("UR:"):
                    if build := build_from_reference_header(part[3:]):
                        found.add(build)
        else:
            lower = line.lower()
            if lower.startswith("##reference="):
                if build := build_from_reference_header(line.partition("=")[2]):
                    found.add(build)
            elif lower.startswith("##assembly="):
                value = line.partition("=")[2].strip().strip('<>"')
                if build := normalize_build(value) or build_from_path(value):
                    found.add(build)
            elif lower.startswith("##contig=<") and line.endswith(">"):
                assembly = _vcf_attributes(line[len("##contig=<") : -1]).get(
                    "assembly", ""
                )
                if assembly and (
                    build := normalize_build(assembly) or build_from_path(assembly)
                ):
                    found.add(build)
    return next(iter(found)) if len(found) == 1 else None


def detect_build(
    lengths: Mapping[str, int] | None = None,
    *,
    signature: str | None = None,
    header: str | None = None,
    metadata_build: str | None = None,
    include_hg18: bool = True,
) -> str | None:
    """Detect the reference build in explicit evidence order:
    sequence MD5/dictionary -> contig name & length (chr1, chrY) ->
    header assembly/reference metadata -> unknown (None)."""
    effective_lengths = (
        lengths
        if lengths is not None
        else (_sequence_lengths(header) if header else {})
    )
    # 1. Sequence MD5 / dictionary signature.
    sig = signature if signature and signature != _UNKNOWN_SIGNATURE else None
    if sig is None and effective_lengths:
        sig = _signature_of_lengths(effective_lengths)
    if sig_build := _build_from_signature(sig):
        if include_hg18 or sig_build != "hg18":
            return sig_build

    # 2. Contig name & length (chr1, chrY) — inconsistent lengths stay unknown.
    if effective_lengths:
        if contig_build_conflict(effective_lengths) is not None:
            return None
        if len_build := build_from_contig_lengths(
            effective_lengths, include_hg18=include_hg18
        ):
            return len_build

    # 3. Header assembly/reference metadata (or caller-supplied metadata build).
    meta = (build_from_header_metadata(header) if header else None) or (
        normalize_build(metadata_build) if metadata_build else None
    )
    if meta is not None and (include_hg18 or meta != "hg18"):
        return meta

    # 4. Unknown.
    return None


def resolve_build(
    override: str | None = None,
    lengths: Mapping[str, int] | None = None,
    *,
    signature: str | None = None,
    header: str | None = None,
    detected: str | None = None,
    metadata_build: str | None = None,
    allowed: Collection[str] | None = None,
    source: str | None = None,
    require: bool = False,
) -> str | None:
    """Resolve the reference build with contradiction checking.

    Evidence order:
    1. Sequence MD5 / dictionary signature
    2. Contig name & length (chr1, chrY)
    3. Header assembly / reference metadata
    4. Unknown (``None``, or ``UsageError`` when ``require=True``)

    When ``override`` (``--build``) is provided alongside recognisable evidence
    that contradicts it, raises ``UsageError`` naming both builds.
    """
    subject = source or "the input"
    declared: str | None = None
    if override is not None and override.strip():
        declared = normalize_build(override)
        if declared is None:
            raise UsageError(
                f"Unrecognised --build {override!r}; expected hg19/GRCh37, "
                "hg38/GRCh38, or t2t/CHM13v2.0."
            )

    effective_lengths = (
        lengths
        if lengths is not None
        else (_sequence_lengths(header) if header else {})
    )
    sig = signature if signature and signature != _UNKNOWN_SIGNATURE else None
    if sig is None and effective_lengths:
        sig = _signature_of_lengths(effective_lengths)
    sig_build = _build_from_signature(sig)

    if sig_build is None and effective_lengths:
        refuse_mixed_builds(effective_lengths, subject)

    found = sig_build or (
        (normalize_build(detected) or detected)
        if detected
        else detect_build(
            effective_lengths,
            signature=sig,
            header=header,
            metadata_build=metadata_build,
            include_hg18=True,
        )
    )

    if declared and found and declared != found:
        override_text = (
            override
            if override and override.strip().lower() == declared
            else f"{override} ({declared})"
        )
        raise UsageError(
            f"--build {override_text} contradicts {subject}'s detected build ({found})."
        )

    resolved = declared or found
    if resolved is None:
        if require:
            raise UsageError(
                f"Could not determine the reference build of {subject}; "
                "pass --build or provide an input with a recognised header."
            )
        return None

    if allowed is not None and resolved not in allowed:
        supported = ", ".join(allowed)
        raise UsageError(
            f"Build {resolved} is not supported here (supported: {supported})."
        )
    return resolved


def fake_data_library_code(build: str) -> str | None:
    key = _build_key(build)
    if key == "hg19":
        return "hg19"
    if is_hg37_build(build):
        return "hs37d5"
    if is_hg38_build(build):
        return "hg38"
    if is_t2t_build(build):
        return "T2Tv20"
    return None
