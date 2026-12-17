"""The liftOver chains reference bootstrap v1 ships, which every tool that
moves coordinates between builds uses (#2609).

Ensembl's assembly-mapping chains (no restrictions on use) link NCBI36, GRCh37
and GRCh38 in both directions; the bootstrap renames their contigs ``chr1`` ...
``chrM`` (``scripts/bootstrap_chains.py``). The T2T consortium's CHM13 v2.0
chains (CC0) link CHM13 with GRCh37 and GRCh38. Nothing downloads a chain at
run time: a missing one means the library needs ``wgsextract data get bootstrap``.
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
    "hg19-chm13v2.chain",
    "63516480fe3b752c35b9e9e08df550c4e595975104a83ccae4716db4cade8b5c",
    6_249_927,
)
CHM13_TO_HG19_CHAIN = _bootstrap_chain(
    "chm13v2-hg19.chain",
    "c498d65fda77a6df62aeee9d1e99966614fa8631f06b85ce36dcb481920a25ce",
    6_249_876,
)
GRCH38_TO_CHM13_CHAIN = _bootstrap_chain(
    "grch38-chm13v2.chain",
    "2a4086a9fda2cbc035ac354b5034dd5fd89f45c1213e046b55ab1b9aaf7b5d2b",
    6_288_201,
)
CHM13_TO_GRCH38_CHAIN = _bootstrap_chain(
    "chm13v2-grch38.chain",
    "f5bd06d6d1ab4e44b22ee150bcd75ee8f1d6709ecb111a9029b64647e0cba8bf",
    6_288_151,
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
    "It ships with the reference bootstrap: run 'wgsextract data get bootstrap' "
    "(Reference page) to install or update it."
)
