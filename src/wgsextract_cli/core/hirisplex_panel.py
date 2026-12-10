"""HIrisPlex-S loci, in the Erasmus MC upload template's column order.

The assay and allele pairs are from Walsh et al. (2017), Table 1, and
Chaitanya et al. (2018), Table 1. The calculator column labels use the
assay's strand, not necessarily the genome's; see docs/hirisplex-s.md.
"""

from __future__ import annotations

from typing import NamedTuple


class Marker(NamedTuple):
    column: str
    chrom: str
    grch37: int
    grch38: int
    chm13: int
    reference_grch: str
    reference_chm13: str
    counted: str
    other: str

    @property
    def rsid(self) -> str:
        return self.column.split("_")[0]

    def position(self, build: str) -> int:
        return {"hg19": self.grch37, "hg38": self.grch38, "t2t": self.chm13}[build]

    def reference(self, build: str) -> str:
        return self.reference_chm13 if build == "t2t" else self.reference_grch

    @property
    def is_insertion(self) -> bool:
        return self.other == ""


# 1-based primary chromosome positions (dbSNP, with the UCSC hg38ToHs1
# chain and hs1 reference sequence for T2T CHM13 v2.0). For N29insA use the
# left anchor of the CAAC context, not the merged dbSNP record's AA interval.
PANEL = (
    Marker(
        "rs312262906_A", "16", 89985750, 89919342, 96005587, "CAAC", "CAAC", "A", ""
    ),
    Marker("rs11547464_A", "16", 89986091, 89919683, 96005928, "G", "G", "A", "G"),
    Marker("rs885479_T", "16", 89986154, 89919746, 96005991, "G", "G", "A", "G"),
    Marker("rs1805008_T", "16", 89986144, 89919736, 96005981, "C", "C", "T", "C"),
    Marker("rs1805005_T", "16", 89985844, 89919436, 96005681, "G", "G", "T", "G"),
    Marker("rs1805006_A", "16", 89985918, 89919510, 96005755, "C", "C", "A", "C"),
    Marker("rs1805007_T", "16", 89986117, 89919709, 96005954, "C", "C", "T", "C"),
    Marker("rs1805009_C", "16", 89986546, 89920138, 96006383, "G", "G", "C", "G"),
    Marker("rs201326893_A", "16", 89986122, 89919714, 96005959, "C", "C", "A", "C"),
    Marker("rs2228479_A", "16", 89985940, 89919532, 96005777, "G", "G", "A", "G"),
    Marker("rs1110400_C", "16", 89986130, 89919722, 96005967, "T", "T", "C", "T"),
    Marker("rs28777_C", "5", 33958959, 33958854, 34080773, "C", "A", "C", "A"),
    Marker("rs16891982_C", "5", 33951693, 33951588, 34073511, "C", "G", "C", "G"),
    Marker("rs12821256_G", "12", 89328335, 88934558, 88916551, "T", "T", "C", "T"),
    Marker("rs4959270_A", "6", 457748, 457748, 316222, "C", "C", "A", "C"),
    Marker("rs12203592_T", "6", 396321, 396321, 254705, "C", "C", "T", "C"),
    Marker("rs1042602_T", "11", 88911696, 89178528, 89098187, "C", "A", "A", "C"),
    Marker("rs1800407_A", "15", 28230318, 27985172, 25727664, "C", "C", "T", "C"),
    Marker("rs2402130_G", "14", 92801203, 92334859, 86564608, "G", "A", "G", "A"),
    Marker("rs12913832_T", "15", 28365618, 28120472, 25862968, "A", "G", "A", "G"),
    Marker("rs2378249_C", "20", 33218090, 34630286, 36353454, "G", "A", "G", "A"),
    Marker("rs12896399_T", "14", 92773663, 92307319, 86537059, "G", "T", "T", "G"),
    Marker("rs1393350_T", "11", 89011046, 89277878, 89197532, "G", "G", "A", "G"),
    Marker("rs683_G", "9", 12709305, 12709305, 12718643, "C", "A", "C", "A"),
    Marker("rs3114908_T", "16", 89383725, 89317317, 95397626, "T", "T", "T", "C"),
    Marker("rs1800414_C", "15", 28197037, 27951891, 25694412, "T", "T", "C", "T"),
    Marker("rs10756819_G", "9", 16858084, 16858086, 16869937, "G", "A", "G", "A"),
    Marker("rs2238289_C", "15", 28453215, 28208069, 25950830, "A", "A", "G", "A"),
    Marker("rs17128291_C", "14", 92882826, 92416482, 86646252, "A", "A", "G", "A"),
    Marker("rs6497292_C", "15", 28496195, 28251049, 25993820, "A", "A", "G", "A"),
    Marker("rs1129038_G", "15", 28356859, 28111713, 25854235, "C", "T", "C", "T"),
    Marker("rs1667394_C", "15", 28530182, 28285036, 26027807, "C", "T", "C", "T"),
    Marker("rs1126809_A", "11", 89017961, 89284793, 89204447, "G", "G", "A", "G"),
    Marker("rs1470608_A", "15", 28288121, 28042975, 25785497, "G", "G", "T", "G"),
    Marker("rs1426654_G", "15", 48426484, 48134287, 45942380, "A", "A", "G", "A"),
    Marker("rs6119471_C", "20", 32785212, 34197406, 35923794, "C", "C", "G", "C"),
    Marker("rs1545397_T", "15", 28187772, 27942626, 25685147, "A", "A", "T", "A"),
    Marker("rs6059655_T", "20", 32665748, 34077942, 35804350, "A", "G", "A", "G"),
    Marker("rs12441727_A", "15", 28271775, 28026629, 25769151, "G", "G", "A", "G"),
    Marker("rs3212355_A", "16", 89984378, 89917970, 96004215, "C", "C", "T", "C"),
    Marker("rs8051733_C", "16", 90024206, 89957798, 96044040, "A", "A", "G", "A"),
)
