"""Shared reference-evidence script for the GATK and Clair3 fakes."""

# What GATK's and Clair3's fakes share for --reference-evidence: a gVCF from
# their VCF and real `samtools depth`.
GVCF_BLOCKS = r"""
import os as _os, subprocess as _subprocess


def write_caller_gvcf(vcf, reads, ref, out, bed, bands, haploid, bcftools, samtools,
                      missed=()):
    # As GATK -ERC GVCF and Clair3 --gvcf: the VCF's records with <NON_REF>
    # added, and <NON_REF> blocks over every other base of ``bed``, by GQ
    # band: GQ 99 at 10 reads or more, 15 below, and 0 (MIN_DP 0) without.
    # Depth leaves out reads deleting a base, as Clair3's does; the anchors
    # of indels it saw but didn't call (``missed``) are no-calls.
    sequence, name = {}, None
    for line in open(ref):
        if line.startswith(">"):
            name = line[1:].split()[0]
            sequence[name] = []
        else:
            sequence[name].append(line.strip())
    sequence = {k: "".join(v) for k, v in sequence.items()}
    depth = _subprocess.run([samtools, "depth", "-aa", "-b", bed, reads],
                            capture_output=True, text=True, check=True).stdout
    header = _subprocess.run([bcftools, "view", "-h", vcf], capture_output=True,
                             text=True, check=True).stdout.splitlines()
    records = _subprocess.run([bcftools, "view", "-H", vcf], capture_output=True,
                              text=True, check=True).stdout.splitlines()
    called = {(r.split("\t")[0], int(r.split("\t")[1]) + i)
              for r in records for i in range(len(r.split("\t")[3]))}
    genotype = "0" if haploid else "0/0"
    blocks = []
    for line in depth.splitlines():
        chrom, pos, here = line.split("\t")
        pos, here = int(pos), int(here)
        if (chrom, pos) in called:
            continue
        gq = 99 if here >= 10 else 15 if here else 0
        band = max([b for b in bands if b <= gq], default=0)
        if (chrom, pos) in missed:
            gq, band = 0, None
        last = blocks[-1] if blocks else None
        if (last and last[0] == chrom and last[2] == pos - 1 and last[5] == band
                and band is not None):
            last[2], last[3], last[4] = pos, min(last[3], here), min(last[4], gq)
        else:
            blocks.append([chrom, pos, pos, here, gq, band])
    rows = [f"{c}\t{a}\t.\t{sequence[c][a - 1]}\t<NON_REF>\t.\t.\tEND={b}\t"
            f"GT:DP:GQ:MIN_DP\t{genotype if band is not None else './.'}:{d}:{gq}:{d}"
            for c, a, b, d, gq, band in blocks]
    variants = []
    for record in records:
        fields = record.split("\t")
        fields[4] += ",<NON_REF>"
        variants.append("\t".join(fields))
    extra = ['##INFO=<ID=END,Number=1,Type=Integer,Description="End">',
             '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">',
             '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="GQ">',
             '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum DP">',
             '##ALT=<ID=NON_REF,Description="Any other allele">']
    extra = [e for e in extra if e.split(",")[0] + "," not in "".join(header)]
    text = "\n".join(header[:-1] + extra + header[-1:] + variants + rows) + "\n"
    unsorted = out + ".unsorted.vcf"
    open(unsorted, "w").write(text)
    _subprocess.run([bcftools, "sort", "-Oz", "-o", out, unsorted], check=True,
                    stdout=_subprocess.DEVNULL)
    _os.unlink(unsorted)
    _subprocess.run([bcftools, "index", "-t", "-f", out], check=True)


def pad_bed(bed, ref, padding):
    # A caller whose reference blocks run ``padding`` bases past its intervals.
    lengths = dict(line.split("\t")[:2] for line in open(ref + ".fai"))
    padded = []
    for line in open(bed).read().splitlines():
        contig, first, last = line.split("\t")[:3]
        padded.append(f"{contig}\t{max(0, int(first) - padding)}\t"
                      f"{min(int(lengths[contig]), int(last) + padding)}\n")
    open(bed, "w").write("".join(padded))


def regions_bed(regions, ref, path):
    # GATK's -L lines (contig, contig:start-end, or a BED) as a BED.
    lengths = dict(line.split("\t")[:2] for line in open(ref + ".fai"))
    with open(path, "w") as bed:
        for item in regions:
            if "\t" in item:
                bed.write(item + "\n")
                continue
            contig, _, span = item.rpartition(":") if ":" in item else (item, "", "")
            first, _, last = span.partition("-")
            bed.write(f"{contig}\t{int(first) - 1 if first else 0}\t"
                      f"{last or lengths[contig]}\n")
"""
