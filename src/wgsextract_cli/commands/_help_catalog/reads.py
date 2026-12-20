"""Help entries for ``reads``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "reads align": _h(
        "<reads stem>_aligned.bam or .cram (+ index); with --species dog|cat, "
        "<reads stem>_<species>.bam/.cram (+ index) and <reads stem>_<species>.vcf.gz (+ .csi).",
        "wgsextract reads align --r1 sample_R1.fastq.gz --r2 sample_R2.fastq.gz --ref hs38.fa",
        "wgsextract reads align --r1 hifi_reads.fastq.gz --preset map-hifi --ref hs38.fa",
        "wgsextract reads align --r1 dog_R1.fastq.gz --r2 dog_R2.fastq.gz --species dog --ref dog.fa",
    ),
    "reads realign": _h(
        "<input stem>_aligned.bam or .cram (+ index); with --keep-fastq, also "
        "<input stem>_R1/_R2.fastq.gz (single-end ONT/PacBio: <input "
        "stem>.fastq.gz). Completed steps are recorded in "
        "<output>.steps.json, so a rerun resumes after a crash.",
        "wgsextract reads realign --input sample_hg19.bam --ref hs38.fa",
        "wgsextract reads realign --input sample_hg19.bam --ref hs38.fa --dry-run",
    ),
    "reads basecall": _h(
        "<POD5 file or folder stem>.<model>[.<modifications>][.subset].bam: "
        "unaligned reads with Dorado's tags (MM/ML with --modified-bases), "
        "beside the POD5 input or in --outdir.",
        "wgsextract reads basecall --input pod5/ --modified-bases 5mCG_5hmCG",
        "wgsextract reads basecall --input pod5/ --model sup --regions-bed panel.bed "
        "--alignment sample_aligned.bam",
        "wgsextract reads basecall --input reads.pod5 --device cpu --model fast",
    ),
    "reads convert": _h(
        "With --to cram: <input stem>.cram (+ .crai); with --to bam: <input "
        "stem>.bam (+ .bai); with --to fastq: <input stem>_R1.fastq.gz and "
        "_R2.fastq.gz (or --r1/--r2 and --se); with --to ubam: <input "
        "stem>_unaligned.bam.",
        "wgsextract reads convert --to cram --input sample.bam --ref hs38.fa",
        "wgsextract reads convert --to bam --input sample.cram",
        "wgsextract reads convert --to fastq --input sample.cram",
        "wgsextract reads convert --to ubam --r1 sample_R1.fastq.gz --r2 "
        "sample_R2.fastq.gz --sample NA12878",
    ),
    "reads sort": _h(
        "<input stem>_sorted.bam or .cram (+ index).",
        "wgsextract reads sort --input sample.bam",
    ),
    "reads unsort": _h(
        "<input stem>_unsorted.bam or .cram.",
        "wgsextract reads unsort --input sample.bam",
    ),
    "reads index": _h(
        "<input>.bai/.crai beside input (or verifies with --verify).",
        "wgsextract reads index --input sample.bam",
    ),
    "reads unindex": _h(
        "Deletes the input's .bai/.crai index; writes no files.",
        "wgsextract reads unindex --input sample.bam",
    ),
    "reads merge": _h(
        "BAM/CRAM: merged.bam or merged.cram (+ index), or --output, keeping each "
        "run's read group under one sample name (SM). FASTQ: <sample>_R1/_R2.fastq.gz "
        "(or _interleaved, or single-end .fastq.gz), BGZF, without changing inputs.",
        "wgsextract reads merge lane1.bam lane2.bam --output sample.bam",
        "wgsextract reads merge run1.bam run2.bam --sample HG002 --output HG002.bam",
        "wgsextract reads merge --input sample_S1_L001_R1_001.fastq.gz --merge-lanes",
    ),
    "reads split": _h(
        "<sample>[_<flowcell>][_L<lane>][_R1|_R2].fastq.gz, BGZF, one per part, "
        "with each part's read count. The source file is not modified.",
        "wgsextract reads split --input sample_interleaved.fastq.gz --split-pairs",
        "wgsextract reads split --input sample_R1.fastq.gz --split-runs",
    ),
    "reads subset": _h(
        "<input stem>_subset.bam (+ .bai).",
        "wgsextract reads subset --input sample.cram --fraction 0.1",
    ),
    "reads extract": _h(
        "A BAM for the selected reads; --region unmapped --fastq also writes FASTQs.",
        "wgsextract reads extract --input sample.cram --region ymt",
        "wgsextract reads extract --input sample.cram --region chr17:43044295-43125483",
        "wgsextract reads extract --input sample.cram --gene BRCA1",
    ),
    "reads region": _h(
        "Per chosen format: <input stem>_mtDNA|Y|Y_MT|autosomes_X.bam (+ .bai), "
        "<input stem>_MT|Y|Y_MT|autosomes_X.vcf.gz (+ .tbi) and .fasta.",
        "wgsextract reads region --input sample.cram --target ymt --formats bam,vcf",
        "wgsextract reads region --input sample.cram --target mt --formats fasta",
        "wgsextract reads region --input sample.cram --target autox --formats vcf,fasta",
    ),
    "reads repair": _h(
        "<input stem>_repaired.bam (+ .bai), or the --output path.",
        "wgsextract reads repair --input ftdna.bam",
    ),
    "reads bin-quality": _h(
        "New BAM/CRAM or BGZF FASTQ with lossy binned qualities, plus a result manifest. "
        "Defaults to WGSEv6/ beside the input. Never replaces an existing output.",
        "wgsextract reads bin-quality --input sample.bam",
        "wgsextract reads bin-quality --input sample.cram --ref hs38.fa --scheme rta3",
        "wgsextract reads bin-quality --input sample_R1.fastq.gz --input-r2 sample_R2.fastq.gz",
        'wgsextract reads bin-quality --input sample.bam --bins "0-2=2,3-14=12,15-29=23,30-=37"',
    ),
    "reads archive": _h(
        "A new .wgfq archive (--output). Source files are not modified.",
        "wgsextract reads archive --r1 sample_R1.fastq.gz --output sample.wgfq",
        "wgsextract reads archive --r1 sample_R1.fastq.gz --r2 sample_R2.fastq.gz --output sample.wgfq",
    ),
    "reads restore": _h(
        "Verified uncompressed FASTQ (--output and, for pairs, --output-r2).",
        "wgsextract reads restore --input sample.wgfq --output sample.fastq",
        "wgsextract reads restore --input sample.wgfq --output sample_R1.fastq --output-r2 sample_R2.fastq",
    ),
}
