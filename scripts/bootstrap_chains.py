"""The liftOver chains reference bootstrap v1 ships (#2609).

Ensembl's human assembly-mapping chains (no use restrictions) cover NCBI36,
GRCh37 and GRCh38 in both directions; the T2T consortium's CHM13 v2.0 chains
(CC0) cover CHM13 to and from GRCh37 and GRCh38. No UCSC chain is shipped.

Ensembl names chromosomes ``1`` ... ``22``, ``X``, ``Y``, ``MT``; some of its
files repeat every chain under a ``chr`` name and add patch or alternate
contigs. :func:`normalize_ensembl_chain` keeps one copy of each primary
chromosome's chains, renamed ``chr1`` ... ``chrM``, so every shipped chain
names contigs as the T2T chains and the CLI's lookups do. The output is
byte-reproducible; the README records each upstream file's URL and SHA-256.
"""

from __future__ import annotations

import gzip
import io
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

ENSEMBL_URL = "https://ftp.ensembl.org/pub/assembly_mapping/homo_sapiens/{}"
T2T_URL = (
    "https://s3-us-west-2.amazonaws.com/human-pangenomics/T2T/CHM13/"
    "assemblies/chain/v1_nflo/{}"
)
_PRIMARY = {*(str(n) for n in range(1, 23)), "X", "Y", "MT"}


@dataclass(frozen=True)
class UpstreamChain:
    """One upstream chain: its URL, pinned SHA-256 and the name it ships as."""

    url: str
    sha256: str
    shipped_as: str
    ensembl: bool

    @property
    def upstream_name(self) -> str:
        return self.url.rsplit("/", 1)[1]


def _ensembl(name: str, sha256: str) -> UpstreamChain:
    return UpstreamChain(
        ENSEMBL_URL.format(f"{name}.chain.gz"),
        sha256,
        f"{name}.chain.gz",
        ensembl=True,
    )


def _t2t(name: str, sha256: str) -> UpstreamChain:
    return UpstreamChain(T2T_URL.format(name), sha256, f"{name}.gz", ensembl=False)


CHAINS: tuple[UpstreamChain, ...] = (
    _ensembl(
        "NCBI36_to_GRCh37",
        "f4cf0033105fe1725d918348ee959a359b4ab1e6dace621d12ee82f4ce66f881",
    ),
    _ensembl(
        "GRCh37_to_NCBI36",
        "dc71582b4bd3acfac619d691ce07b20cdafabcad3831b2f2aa7721c06335b9e6",
    ),
    _ensembl(
        "GRCh37_to_GRCh38",
        "351de3cd4a01d9fcffd38881981767b697090d2eba876740891b96d5c546b100",
    ),
    _ensembl(
        "GRCh38_to_GRCh37",
        "6bee5bfdd6defc0fb2bd388ef51819c32bbfae1d3e7a3345aa5ebbdc3dd492b1",
    ),
    _ensembl(
        "NCBI36_to_GRCh38",
        "404ee3fe1ccd4aeda0ee402b23a69daa442f3b672e9a27239de45205637f61af",
    ),
    _ensembl(
        "GRCh38_to_NCBI36",
        "eed324edba01ee31c0bdb581cff1d37b947416a1805d71fbb84375febb378b16",
    ),
    _t2t(
        "hg19-chm13v2.chain",
        "63516480fe3b752c35b9e9e08df550c4e595975104a83ccae4716db4cade8b5c",
    ),
    _t2t(
        "chm13v2-hg19.chain",
        "c498d65fda77a6df62aeee9d1e99966614fa8631f06b85ce36dcb481920a25ce",
    ),
    _t2t(
        "grch38-chm13v2.chain",
        "2a4086a9fda2cbc035ac354b5034dd5fd89f45c1213e046b55ab1b9aaf7b5d2b",
    ),
    _t2t(
        "chm13v2-grch38.chain",
        "f5bd06d6d1ab4e44b22ee150bcd75ee8f1d6709ecb111a9029b64647e0cba8bf",
    ),
)


def _chr(name: str) -> str | None:
    """``chrN``/``chrM`` for a primary Ensembl or ``chr`` name, else None."""
    bare = name[3:] if name.startswith("chr") else name
    if bare == "M":
        bare = "MT"
    if bare not in _PRIMARY:
        return None
    return "chrM" if bare == "MT" else f"chr{bare}"


def _chains(lines: Iterable[str]) -> Iterator[tuple[list[str], list[str]]]:
    """Each chain's header fields and its alignment lines."""
    header: list[str] | None = None
    body: list[str] = []
    for line in lines:
        text = line.rstrip("\r\n")
        if text.startswith("chain"):
            if header is not None:
                yield header, body
            header, body = text.split(), []
        elif text.strip() and header is not None:
            body.append(text.strip())
    if header is not None:
        yield header, body


def normalize_ensembl_chain(text: str) -> str:
    """Ensembl chain text with primary chromosomes only, named ``chrN``/``chrM``,
    each chain once (Ensembl repeats some under ``chr`` names), in input order,
    numbered from 1."""
    seen: set[tuple[str, ...]] = set()
    out: list[str] = []
    for header, body in _chains(text.splitlines()):
        if len(header) < 12:
            raise SystemExit(f"Malformed chain header: {' '.join(header)}")
        source, target = _chr(header[2]), _chr(header[7])
        if source is None or target is None:
            continue
        renamed = [*header[:2], source, *header[3:7], target, *header[8:12]]
        key = (*renamed, *body)
        if key in seen:
            continue
        seen.add(key)
        out.append(" ".join([*renamed, str(len(seen))]))
        out.extend(body)
        out.append("")
    if not out:
        raise SystemExit("No primary-chromosome chains found.")
    return "\n".join(out) + "\n"


def gzip_bytes(data: bytes) -> bytes:
    """Deterministic gzip (no name, mtime 0)."""
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as packed:
        packed.write(data)
    return buffer.getvalue()


def shipped_chain(chain: UpstreamChain, upstream: Path) -> bytes:
    """The bytes the bootstrap ships for ``chain`` from its verified upstream file."""
    raw = upstream.read_bytes()
    if not chain.ensembl:
        return gzip_bytes(raw)
    text = gzip.decompress(raw).decode("ascii")
    return gzip_bytes(normalize_ensembl_chain(text).encode("ascii"))


def readme_section() -> str:
    """The bootstrap README's chain section: sources, terms and upstream pins."""
    lines = [
        "Liftover chain files (Ensembl, T2T consortium):",
        "-- used wherever coordinates move between builds: microarray kit",
        "   formats, microarray liftover, AADR exports and Y-DNA tools.",
        "   Ensembl assembly-mapping chains (no restrictions on use) cover",
        "   NCBI36/GRCh37/GRCh38 in both directions; their contigs are",
        "   renamed chr1..chr22, chrX, chrY, chrM and patch/alternate contigs",
        "   dropped. T2T consortium CHM13 v2.0 chains are public domain (CC0)",
        "   and shipped gzip-compressed. Upstream files (SHA-256):",
    ]
    for chain in CHAINS:
        lines.append(f"* {chain.shipped_as}")
        lines.append(f"    {chain.url}")
        lines.append(f"    {chain.sha256}")
    return "\n".join(lines) + "\n"
