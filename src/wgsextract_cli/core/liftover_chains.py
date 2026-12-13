"""The liftOver chains reference bootstrap v1 ships, which every tool that
moves coordinates between builds uses (#2609).

Ensembl's assembly-mapping chains (no restrictions on use) link NCBI36, GRCh37
and GRCh38 in both directions; the bootstrap renames their contigs ``chr1`` ...
``chrM`` (``scripts/bootstrap_chains.py``). The T2T consortium's CHM13 v2.0
chains (CC0) link CHM13 with GRCh37 and GRCh38. Nothing downloads a chain at
run time: a missing one means the library needs ``wgsextract ref bootstrap``.
Each is pinned by the SHA-256 of the copy the bootstrap ships.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChainSource:
    """A liftOver chain: its library file name, the SHA-256 of the copy the
    bootstrap ships and its size in bytes. ``urls`` stays empty: chains come
    only with the bootstrap."""

    name: str
    urls: tuple[str, ...]
    sha256: str
    notice: str = ""
    size: int | None = None


def _bootstrap_chain(name: str, sha256: str, size: int) -> ChainSource:
    return ChainSource(name, (), sha256, size=size)


NCBI36_TO_GRCH37_CHAIN = _bootstrap_chain(
    "NCBI36_to_GRCh37.chain.gz",
    "2956905f8c4431bc241162021afde9424d9a61c95e1b4cae6789bc4e1248d4c4",
    15_343,
)
GRCH37_TO_NCBI36_CHAIN = _bootstrap_chain(
    "GRCh37_to_NCBI36.chain.gz",
    "078795cc41b11526b405ac869599dcffaedca3f33855360037b455b8372200d1",
    18_576,
)
GRCH37_TO_GRCH38_CHAIN = _bootstrap_chain(
    "GRCh37_to_GRCh38.chain.gz",
    "9b1c468a144fa212c5c174ddf7044000c43c6087874fc84a7542a05895ff7edf",
    76_870,
)
GRCH38_TO_GRCH37_CHAIN = _bootstrap_chain(
    "GRCh38_to_GRCh37.chain.gz",
    "2e56b1b7812c4f0de03220735e4a4e5cfba5247c5c74aa8495ff2605983071c9",
    118_299,
)
NCBI36_TO_GRCH38_CHAIN = _bootstrap_chain(
    "NCBI36_to_GRCh38.chain.gz",
    "21089017daf15e00e4d5d268ea9b89d174df4d35f8fc659d3d153d53db84411c",
    88_384,
)
GRCH38_TO_NCBI36_CHAIN = _bootstrap_chain(
    "GRCh38_to_NCBI36.chain.gz",
    "c87d02e922a0cf76e378ff6bee148c61d116f050948d98f4778655a60c12de93",
    131_214,
)
HG19_TO_CHM13_CHAIN = _bootstrap_chain(
    "hg19-chm13v2.chain.gz",
    "b456fa55615de6830472ea5601ca410d9cfb2a34670f1dc21f4878f408ef3621",
    2_111_999,
)
CHM13_TO_HG19_CHAIN = _bootstrap_chain(
    "chm13v2-hg19.chain.gz",
    "d20be71909b33b0219ad02188103a21601ef13cd9604600341af67672b07886f",
    2_112_633,
)
GRCH38_TO_CHM13_CHAIN = _bootstrap_chain(
    "grch38-chm13v2.chain.gz",
    "8ac857ce68ddf982827cbfe2c250c2ac00d5d22337986ee77c07dd0e462cbee2",
    2_126_356,
)
CHM13_TO_GRCH38_CHAIN = _bootstrap_chain(
    "chm13v2-grch38.chain.gz",
    "0b45e3250d0daee1993540bc85041a9925711d310116dc8b98d941ee020ff45e",
    2_126_993,
)

# By (source, target) build key: hg18 (NCBI36), hg19 (GRCh37), hg38 (GRCh38),
# t2t (CHM13 v2.0).
CHAINS: dict[tuple[str, str], ChainSource] = {
    ("hg18", "hg19"): NCBI36_TO_GRCH37_CHAIN,
    ("hg19", "hg18"): GRCH37_TO_NCBI36_CHAIN,
    ("hg19", "hg38"): GRCH37_TO_GRCH38_CHAIN,
    ("hg38", "hg19"): GRCH38_TO_GRCH37_CHAIN,
    ("hg18", "hg38"): NCBI36_TO_GRCH38_CHAIN,
    ("hg38", "hg18"): GRCH38_TO_NCBI36_CHAIN,
    ("hg19", "t2t"): HG19_TO_CHM13_CHAIN,
    ("t2t", "hg19"): CHM13_TO_HG19_CHAIN,
    ("hg38", "t2t"): GRCH38_TO_CHM13_CHAIN,
    ("t2t", "hg38"): CHM13_TO_GRCH38_CHAIN,
}

MISSING_CHAIN_HINT = (
    "It ships with the reference bootstrap: run 'wgsextract ref bootstrap' "
    "(Reference page) to install or update it."
)
