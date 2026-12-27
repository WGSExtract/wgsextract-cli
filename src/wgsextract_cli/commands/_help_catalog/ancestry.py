"""Help entries for ``ancestry``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "ancestry admixture": _h(
        "<stem>.ancestry.tsv: K=7 and K=12 mixture shares with confidence intervals.",
        "wgsextract ancestry admixture --input sample.cram",
        "wgsextract ancestry admixture --input 23andme_raw.txt",
    ),
    "ancestry relate": _h(
        "relate.samples.tsv, relate.pairs.tsv, HTML and somalier/ sketches; "
        "--segments adds a segments_*/ folder with one folder per pair. "
        "See docs/relate.md.",
        "wgsextract ancestry relate me.cram",
        "wgsextract ancestry relate child.cram mother.cram father.cram --ped trio.ped",
        "wgsextract ancestry relate me.cram somalier/cousin.somalier --no-ancestry",
        "wgsextract ancestry relate a.vcf.gz b.vcf.gz c.vcf.gz --segments --segment-sites panel.vcf.gz",
    ),
    "ancestry roh": _h(
        "<stem>.roh.tsv (runs), <stem>.roh.json (wgsextract.roh/1: evidence, "
        "scope, F_ROH, isodisomy review flags, provenance) and "
        "<stem>.roh.markers.tsv.gz.",
        "wgsextract ancestry roh --input sample.vcf.gz --af-file gnomad.genomes.v4.1.sites.chr15.vcf.bgz --regions chr15",
        "wgsextract ancestry roh --input sample.vcf.gz --af-file 1kgp_af.vcf.gz --af-tag EUR_AF",
    ),
}
