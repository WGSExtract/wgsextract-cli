"""Group-owned evidence and the one notice shared by CLI and API runs."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from wgsextract_cli.core.certification import (
    LEVEL_CRITERIA,
    CertificationEvidence,
    CertificationLevel,
)

if TYPE_CHECKING:
    from wgsextract_cli.core.results import CommandResult

REPO = "https://github.com/WGSExtract/wgsextract-cli"


@dataclass(frozen=True)
class Certification:
    level: CertificationLevel
    summary: str
    reviewed: str
    links: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ()

    def evidence(self) -> CertificationEvidence:
        return {
            "summary": self.summary,
            "links": list(self.links),
            "platforms": list(self.platforms),
            "reviewed": self.reviewed,
        }

    def describe(self) -> str:
        return f"Certification: {self.level.value}. {self.summary}"


def tested(
    reviewed: str, test: str, summary: str = "Covered by fixture tests.", *links: str
) -> Certification:
    return Certification(
        CertificationLevel.TESTED,
        summary,
        reviewed,
        (f"{REPO}/blob/main/tests/{test}", *links),
    )


def experimental(reviewed: str, summary: str, *links: str) -> Certification:
    return Certification(CertificationLevel.EXPERIMENTAL, summary, reviewed, links)


def validated(
    reviewed: str, summary: str, platforms: tuple[str, ...], *links: str
) -> Certification:
    return Certification(
        CertificationLevel.VALIDATED, summary, reviewed, links, platforms
    )


BUILTIN_CERTIFICATIONS: Mapping[str, Certification] = {
    "help": tested("2026-11-25", "test_cli_help.py", "CLI discovery and help tests."),
    "config": tested(
        "2026-11-25", "test_core_cli.py", "Local CLI configuration tests."
    ),
}

GROUP_CERTIFICATIONS: Mapping[str, Mapping[str, Certification]] = {
    "info": {
        "info": tested(
            "2026-11-25",
            "test_info.py",
            "Alignment statistics checked against fixture records.",
        ),
        "info calculate-coverage": tested(
            "2026-11-25",
            "test_info_targets.py",
            "Target depth and enrichment checked on fixture alignments.",
        ),
        "info coverage-sample": tested(
            "2026-11-25",
            "test_info.py",
            "Sampled chromosome breadth checked on fixture alignments with reference gaps.",
        ),
        "info gene": tested(
            "2026-11-25",
            "test_exon_callability.py",
            "Exon coverage and callability checked on fixture alignments.",
        ),
        "info chip": tested(
            "2026-11-25",
            "test_microarray_revisions.py",
            "Chip revision identification and listing checked on fixture microarray files.",
        ),
    },
    "tools": {
        "tools check": tested(
            "2026-11-25",
            "test_dependency_probes.py",
            "Local dependency probes checked.",
        ),
        "tools list": tested(
            "2026-11-25", "test_deps_manage.py", "Local dependency inventory checked."
        ),
        "tools ready": tested(
            "2026-11-25", "test_deps_ready.py", "Local dependency readiness checked."
        ),
        "tools needs": tested(
            "2026-11-25",
            "test_ref_needs.py",
            "Offline readiness checked against fixture resource states.",
        ),
        "tools install": experimental(
            "2026-11-25",
            "External installers are mocked in fixture tests.",
            f"{REPO}/blob/main/tests/test_deps_manage.py",
        ),
        "tools remove": experimental(
            "2026-11-25",
            "External uninstallers are mocked in fixture tests.",
            f"{REPO}/blob/main/tests/test_deps_manage.py",
        ),
        "tools model clair3-onnx": experimental(
            "2026-12-01",
            "Linux x64 export for the pinned Clair3 SUP v400 checkpoints only.",
            f"{REPO}/issues/1120",
        ),
    },
    "example-genome": {
        "example-genome list": tested(
            "2026-11-25",
            "test_logic.py",
            "Local example catalog entries and tag selection checked.",
        ),
        "example-genome download": experimental(
            "2026-11-25",
            "Resume and publication are exercised against a local HTTP server, but public sources and all transports are not qualified.",
            f"{REPO}/blob/main/tests/test_download_file_http.py",
        ),
    },
    "bam": {
        "bam to-cram": tested(
            "2026-11-25",
            "test_cram_reference.py",
            "CRAM conversion and reference handling checked on fixtures.",
        ),
        "bam to-bam": tested(
            "2026-11-25",
            "test_bam_commands.py",
            "BAM conversion checked on fixture alignments.",
        ),
        "bam unalign": tested(
            "2026-11-25",
            "test_bam_unalign_paths.py",
            "FASTQ output checked on fixture alignments.",
        ),
        "bam identify": tested(
            "2026-11-25",
            "test_bam_commands.py",
            "Build identification checked on fixture alignments.",
        ),
        "bam to-ubam": tested(
            "2026-11-25",
            "test_bam_to_ubam.py",
            "Unmapped BAM conversion checked on fixture alignments.",
        ),
    },
    "fastq": {
        "fastq info": tested(
            "2026-12-01",
            "test_fastq_info.py",
            "Fixture FASTQ sets described: layout, mates, lanes, runs and read counts.",
        ),
        "fastq merge": tested(
            "2026-11-29",
            "test_fastq_sets.py",
            "Per-lane and per-run fixture FASTQs merged and interleaved; reads checked.",
        ),
    },
    "dev": {
        "dev fake-data": tested(
            "2026-11-25",
            "test_fake_data_generation.py",
            "Generated fixture alignments and variants checked with real tools.",
        ),
        "dev benchmark": tested(
            "2026-11-25",
            "test_benchmark.py",
            "Benchmark orchestration and outputs checked on fixture inputs.",
        ),
    },
    "extract": {
        "extract hirisplex-s": tested(
            "2026-12-09",
            "test_extract_hirisplex.py",
            "HIrisPlex-S allele counts and no-calls checked on synthetic inputs.",
        ),
        "extract region": tested(
            "2026-11-25",
            "test_extract_region.py",
            "Regional BAM and CRAM outputs checked on fixture alignments.",
        ),
    },
    "microarray": {
        "microarray": validated(
            "2026-11-25",
            "HG00096 GRCh38 and CHM13 vendor exports compared with independent chip truth in sampled windows, not at every chip site.",
            ("Linux",),
            f"{REPO}/blob/main/docs/microarray-benchmarks.md",
            f"{REPO}/blob/main/docs/install_testing.md#what-one-run-covers",
            f"{REPO}/blob/main/tests/test_microarray_chm13_integration.py",
        ),
        "microarray compare": tested(
            "2026-11-30",
            "test_microarray_compare.py",
            "Pairwise RAW file comparison, XY PAR reconciliation, and haploid/diploid X matching checked on fixture and full-chip exports.",
        ),
        "microarray merge": tested(
            "2026-11-30",
            "test_microarray_merge.py",
            "Multi-file RAW merge (2-10 files), conflict policies, XY PAR reconciliation, and vendor template projection checked on fixtures and full-chip exports.",
        ),
        "microarray liftover": tested(
            "2026-12-01",
            "test_microarray_liftover.py",
            "RAW build liftover with fixture chains: positions, dropped and colliding markers, inverted-region complements, vendor layout and header rewrite, chain availability and refusals.",
        ),
    },
    "raw": {
        "raw info": tested(
            "2026-12-07",
            "test_raw_dfasta_info.py",
            "Fast header/index summary and detailed per-contig composition, sex inference, integrity checks, and M5 verification checked on synthetic .dfna and .dfna.gz files.",
        ),
        "raw compare": tested(
            "2026-12-07",
            "test_raw_dfasta_compare.py",
            "Pairwise dFASTA-vs-dFASTA (SNVs, deletions, insertion contigs, regions) and dFASTA-vs-microarray concordance and mismatch reporting checked on synthetic fixtures.",
        ),
        "raw phase": tested(
            "2026-12-07",
            "test_raw_dfasta_phase.py",
            "Mendelian trio and duo phasing of child .dfna into maternal and paternal .hfna.gz across autosomes, deletions, insertion contigs, chrM, chrY, and male chrX.",
        ),
    },
    "lineage": {
        "lineage y": tested(
            "2026-11-25",
            "test_lineage_chm13_parity.py",
            "Fixture lineage results compared across reference builds.",
        ),
        "lineage y-str": tested(
            "2026-11-25", "test_ystr.py", "Fixture Y-STR outputs and no-call cases."
        ),
        "lineage mt": tested(
            "2026-11-25",
            "test_lineage_haplogroups.py",
            "Fixture mitochondrial input and lineage checks.",
        ),
        "lineage y-private": experimental(
            "2026-11-25",
            "Private Y variants are research evidence, not confirmed novel lineage markers.",
            f"{REPO}/blob/main/tests/test_y_private.py",
        ),
    },
    "ancestry": {
        "ancestry admixture": experimental(
            "2026-11-25",
            "Reference-dependent ancestry estimates are not clinical classifications.",
            f"{REPO}/blob/main/tests/test_qc_ancestry.py",
        ),
        "ancestry relate": tested(
            "2026-11-25",
            "test_somalier_relate.py",
            "Relatedness inputs and output checked on fixture genotypes.",
        ),
        "ancestry roh": tested(
            "2026-11-25",
            "test_qc_roh.py",
            "ROH calls and abstention checked on fixture VCFs.",
        ),
    },
    "health": {
        "health acmg": experimental(
            "2026-11-25",
            "Research-only interpretation; no clinical classification is certified.",
            f"{REPO}/blob/main/docs/acmg.md",
        ),
        "health pgx": experimental(
            "2026-11-25",
            "Research pharmacogenomics; fixture workflow tests do not qualify medical recommendations.",
            f"{REPO}/blob/main/tests/test_pharmcat.py",
        ),
        "health callability": tested(
            "2026-11-25",
            "test_reference_evidence.py",
            "Reference and no-call evidence checked on fixture gVCFs.",
        ),
        "health cyp2d6": experimental(
            "2026-11-25",
            "Caller integration fixtures do not qualify CYP2D6 results.",
            f"{REPO}/blob/main/tests/test_genotyping.py",
        ),
        "health hla": experimental(
            "2026-11-25",
            "Caller integration fixtures do not qualify HLA results.",
            f"{REPO}/blob/main/tests/test_genotyping.py",
        ),
        "health paralogs": experimental(
            "2026-11-25",
            "Integration fixtures do not qualify Paraphase calls.",
            f"{REPO}/blob/main/tests/test_typing_paraphase.py",
        ),
        "health smn": experimental(
            "2026-11-25",
            "Caller integration fixtures do not qualify SMN results.",
            f"{REPO}/blob/main/tests/test_genotyping.py",
        ),
        "health repeats": validated(
            "2026-11-25",
            "HG002 ONT repeats compared with GIAB and PacBio PureTarget expansions; long or weakly supported alleles remain uncertain.",
            ("Linux",),
            f"{REPO}/blob/main/docs/ont.md#repeat-expansions",
            f"{REPO}/blob/main/tests/test_typing_str_long_reads.py",
        ),
        "health target-cnv": tested(
            "2026-11-25",
            "test_typing_target_cnv.py",
            "Target-depth and callability checks on fixture alignments; not a clinical validation.",
        ),
        "health pgs": experimental(
            "2026-11-25",
            "Research-only polygenic scores; fixture checks are not clinical calibration.",
            f"{REPO}/blob/main/tests/test_pgs.py",
        ),
        "health panel bed": tested(
            "2026-11-25",
            "test_panel.py",
            "Panel coordinates, aliases and clipping checked on fixture references.",
        ),
        "health panel check": tested(
            "2026-11-25",
            "test_panel_spec.py",
            "Panel inputs and interpretation checked against fixtures.",
        ),
        "health panel audit": experimental(
            "2026-11-25",
            "Capability checks are not a validation of diagnostic completeness.",
            f"{REPO}/blob/main/tests/test_panel_expected_counts.py",
        ),
    },
    "call": {
        "call impute": validated(
            "2026-11-25",
            "HG002 ~1× GLIMPSE2 chr21/22 pilot cross-checked against GIAB; not all depths, ancestries or imputation engines.",
            ("macOS",),
            f"{REPO}/issues/1118#issuecomment-7172655613",
            f"{REPO}/blob/main/tests/test_imputation.py",
        ),
        "call phase": validated(
            "2026-11-25",
            "LongPhase and WhatsHap scored against GIAB phasing on HG002 chr20 ONT and a HiFi slice; no whole-genome claim.",
            ("Linux",),
            f"{REPO}/blob/main/docs/ont.md#phasing",
            f"{REPO}/blob/main/tests/test_phasing.py",
        ),
        "call sv": validated(
            "2026-11-25",
            "HG002 ONT Sniffles calls scored against GIAB SV truth; does not qualify Delly or other read types.",
            ("Linux",),
            f"{REPO}/blob/main/docs/ont.md#validation-on-giab-hg002",
            f"{REPO}/blob/main/tests/test_ont_hg002.py",
        ),
        "call cnv": experimental(
            "2026-11-25",
            "Integration fixtures do not qualify CNV accuracy.",
            f"{REPO}/blob/main/tests/test_structural.py",
        ),
        "call small": tested(
            "2026-11-25",
            "test_vcf_callers.py",
            "Caller dispatch and VCF outputs tested on fixtures.",
        ),
        "call all": tested(
            "2026-11-25",
            "test_vcf_call.py",
            "SNP/indel and gVCF orchestration checked on fixture alignments.",
        ),
        "call y": tested(
            "2026-11-25",
            "test_extract_commands.py",
            "Haploid Y calling checked against a planted SNP.",
        ),
        "call mt": tested(
            "2026-11-25",
            "test_extract_commands.py",
            "Haploid mitochondrial calling checked against a planted SNP.",
        ),
    },
    "consensus": {
        "consensus apply": tested(
            "2026-11-25",
            "test_vcf_consensus.py",
            "Consensus sequence checked on fixture variants and references.",
        ),
        "consensus to-gvcf": tested(
            "2026-11-30",
            "test_raw_diploid_fasta.py",
            "Diploid .dfna-to-gVCF reconstruction, M5/LN verification, haploid contig support, and full round-trip fidelity checked on synthetic and multi-contig fake genomes.",
        ),
        "consensus dfasta": tested(
            "2026-11-30",
            "test_raw_diploid_fasta.py",
            "gVCF-to-.dfna conversion covering IUPAC het SNVs, BDHV het deletions, homozygous deletions, insertion contigs, ref-N vs unread '.', and header M5/LN checked on synthetic and multi-contig fake genomes.",
        ),
        "consensus mt": tested(
            "2026-11-25",
            "test_extract_commands.py",
            "Mitochondrial consensus checked against a planted SNP.",
        ),
    },
    "annotate": {
        "annotate chain": tested(
            "2026-11-25",
            "test_vcf_chain.py",
            "Local annotation chains checked against fixture variants and artifacts.",
        ),
        "annotate alphamissense": tested(
            "2026-11-25",
            "test_vcf_annotations.py",
            "AlphaMissense scores checked on fixture variants.",
        ),
        "annotate spliceai": tested(
            "2026-11-25",
            "test_vcf_annotations.py",
            "SpliceAI scores checked on fixture variants.",
        ),
        "annotate gerp": tested(
            "2026-11-25",
            "test_vcf_bigwig_scores.py",
            "GERP annotation checked on fixture score tracks.",
        ),
        "annotate cadd": tested(
            "2026-11-25",
            "test_vcf_annotations.py",
            "CADD score annotation checked on fixture alleles.",
        ),
        "annotate phylop": tested(
            "2026-11-25",
            "test_vcf_bigwig_scores.py",
            "phyloP annotation checked on fixture score tracks.",
        ),
        "annotate gtex": tested(
            "2026-11-27",
            "test_gtex.py",
            "Exact-ALT GTEx associations checked on fixtures and HG002 GRCh38.",
            f"{REPO}/issues/1662#issuecomment-7234989350",
        ),
        "annotate regulatory": tested(
            "2026-11-25",
            "test_regulatory.py",
            "Per-ALT SCREEN overlap checked on fixtures.",
        ),
        "annotate pharmgkb": tested(
            "2026-11-25",
            "test_pharmgkb.py",
            "PharmGKB annotations checked on fixture variants.",
        ),
        "annotate gnomad-sv": tested(
            "2026-11-25",
            "test_sv_frequency.py",
            "Structural-variant frequency matching checked on fixtures.",
        ),
        "annotate gnomad": tested(
            "2026-11-25",
            "test_gnomad_af.py",
            "Frequency annotation checked on fixture alleles.",
        ),
        "annotate revel": tested(
            "2026-11-25",
            "test_vcf_annotations.py",
            "REVEL score annotation checked on fixture alleles.",
        ),
        "annotate clinvar": tested(
            "2026-11-25",
            "test_clinvar_matching.py",
            "Allele matching checked against local ClinVar fixtures.",
        ),
        "annotate custom": tested(
            "2026-11-25",
            "test_vcf_basic.py",
            "Annotation field copying checked with real bcftools.",
        ),
        "annotate vep": tested(
            "2026-11-25",
            "test_vep_rs.py",
            "Fixture annotation output checked; not all engines and options are qualified.",
        ),
    },
    "vcf": {
        "vcf clair3-onnx": experimental(
            "2026-12-01",
            "Checks inference only; not a native Windows BAM-to-VCF pipeline.",
            f"{REPO}/issues/1120",
        ),
        "vcf filter": tested(
            "2026-11-25",
            "test_vcf_commands.py",
            "Filtering of fixture variants checked with bcftools.",
        ),
        "vcf export": tested(
            "2026-11-25",
            "test_vcf_table.py",
            "Tabular exports checked against fixture variant calls.",
        ),
        "vcf repair": tested(
            "2026-11-25",
            "test_vcf_prepare.py",
            "Normalization, indexing and legacy FTDNA FILTER repair checked on fixture VCFs.",
        ),
        "vcf compare": validated(
            "2026-11-25",
            "Normalized allele and gVCF comparison checked on a 12 kb HG002 slice; no whole-genome or inheritance claim.",
            ("Linux",),
            f"{REPO}/issues/1295#issuecomment-7160979567",
            f"{REPO}/blob/main/tests/test_vcf_compare.py",
        ),
        "vcf info": tested(
            "2026-11-25",
            "test_vcf_info.py",
            "VCF statistics and build checks on fixtures.",
        ),
        "vcf index": tested(
            "2026-11-25", "test_vcf_info.py", "Tabix and CSI indexes of fixture VCFs."
        ),
        "vcf unindex": tested(
            "2026-11-25", "test_vcf_info.py", "Index removal on fixture VCFs."
        ),
        "vcf compress": tested(
            "2026-11-25",
            "test_vcf_info.py",
            "Gzip and plain fixture VCFs recompressed as BGZF, content unchanged.",
        ),
        "vcf sort": tested(
            "2026-11-25",
            "test_vcf_info.py",
            "Unsorted and sorted fixture VCFs coordinate-sorted into indexed BGZF VCFs.",
        ),
        "vcf gvcf-to-vcf": tested(
            "2026-11-25",
            "test_vcf_info.py",
            "Variant calls of fixture GATK and bcftools gVCFs checked with bcftools.",
        ),
        "vcf merge": tested(
            "2026-11-25",
            "test_vcf_call.py",
            "Fixture SNP, indel and SV VCFs merged and checked with bcftools.",
        ),
        "vcf trio": tested(
            "2026-11-25",
            "test_trio_vcfs.py",
            "Trio sample and inheritance states checked on fixture variants.",
        ),
    },
    "cohort": {
        "cohort export-burden": tested(
            "2026-12-01",
            "test_cohort_burden.py",
            "Private burden genotype, set and covariate files checked on fixture VCFs.",
        ),
        "cohort export-beacon": tested(
            "2026-12-01",
            "test_cohort.py",
            "Aggregate disclosure and Beacon v2 schemas checked on fixture VCFs.",
        ),
        "cohort summarize": tested(
            "2026-11-25",
            "test_cohort.py",
            "Disclosure thresholds and summaries checked on fixture VCFs.",
        ),
    },
    "qc": {
        "qc fastp": tested(
            "2026-11-25", "test_qc_commands.py", "FASTQ processing checked on fixtures."
        ),
        "qc fastqc": tested(
            "2026-11-25",
            "test_qc_commands.py",
            "FastQC reports checked on fixtures when installed.",
        ),
        "qc multiqc": tested(
            "2026-11-25",
            "test_qc_commands.py",
            "MultiQC reports checked on fixtures when installed.",
        ),
        "qc multiqc-metrics": tested(
            "2026-11-25",
            "test_multiqc_metrics.py",
            "Custom content checked against fixture manifests.",
        ),
        "qc vcf": tested(
            "2026-11-25",
            "test_qc_commands.py",
            "bcftools statistics and alternate engine dispatch checked on fixtures; not all report metrics are qualified.",
        ),
        "qc contamination": tested(
            "2026-11-25",
            "test_contamination.py",
            "Fixture contamination workflow and report checks.",
        ),
    },
    "ref": {
        "ref aadr": experimental(
            "2026-11-25",
            "Resource acquisition fixtures do not qualify upstream AADR releases.",
            f"{REPO}/blob/main/docs/aadr.md",
        ),
        "ref ybrowse": tested(
            "2026-11-25",
            "test_ybrowse.py",
            "YBrowse resource preparation checked on fixtures.",
        ),
        "ref somalier": tested(
            "2026-11-25",
            "test_somalier_relate.py",
            "Resource install, validation and removal checked with fixture archives.",
        ),
        "ref ancestry": tested(
            "2026-11-25",
            "test_qc_ancestry.py",
            "Reference panel installation and reuse checked on fixtures.",
        ),
        "ref yleaf": tested(
            "2026-12-11",
            "test_ref_needs.py",
            "Yleaf tree and prediction table installation, status, and removal checked on fixtures.",
        ),
        "ref haplogrep": tested(
            "2026-12-11",
            "test_ref_needs.py",
            "Haplogrep tree installation, status, and removal checked on fixtures.",
        ),
        "ref gnomad-sv": tested(
            "2026-11-25",
            "test_sv_frequency.py",
            "Structural-variant resource preparation checked on fixtures.",
        ),
        "ref imputation": tested(
            "2026-11-25",
            "test_imputation.py",
            "Panel installation and reuse checked with fixture GLIMPSE2 resources.",
        ),
        "ref download": tested(
            "2026-11-25",
            "test_download_file_http.py",
            "The shared downloader's checksum verification and local publication are tested against a local HTTP server.",
        ),
        "ref index": validated(
            "2026-11-25",
            "Canonical hs38 BWA index used in the HG002 30× Windows qualification; other indexes were not part of that run.",
            ("Windows",),
            f"{REPO}/issues/1024#issuecomment-7046241211",
            f"{REPO}/blob/main/tests/test_ref_commands.py",
        ),
        "ref dense-sa": tested(
            "2026-11-25",
            "test_dense_suffix_array.py",
            "Dense suffix array artifacts checked on fixture FASTAs.",
        ),
        "ref count-ns": tested(
            "2026-11-25",
            "test_ref_commands.py",
            "Known N runs counted in fixture FASTAs.",
        ),
        "ref verify": tested(
            "2026-11-25",
            "test_ref_commands.py",
            "Reference checks exercised with real faidx and fixture FASTAs.",
        ),
        "ref library": tested(
            "2026-11-25",
            "test_ref_commands.py",
            "Local reference inventory and resource state checked.",
        ),
        "ref status": tested(
            "2026-11-25",
            "test_ref_status.py",
            "Resource inventory checked in a local fixture library.",
        ),
        "ref recheck": experimental(
            "2026-11-25",
            "Release comparison fixtures do not establish real-data correctness.",
            f"{REPO}/blob/main/tests/test_release_recheck_delta.py",
        ),
        "ref test-genome": tested(
            "2026-11-25",
            "test_ref_test_genome.py",
            "Build identification checked on fixture references and alignments.",
        ),
        "ref gene-map": tested(
            "2026-11-25",
            "test_gene_map.py",
            "Gene maps and aliases checked on fixture annotations.",
        ),
        "ref cytobands": tested(
            "2026-11-25",
            "test_cytobands.py",
            "Cytoband normalization checked on fixture resources.",
        ),
        "ref regulatory": tested(
            "2026-11-25",
            "test_regulatory.py",
            "SCREEN track acquisition checked on fixtures.",
        ),
        "ref gtex": tested(
            "2026-11-27",
            "test_gtex.py",
            "Pinned GTEx archive installation checked on fixtures and the full release.",
            f"{REPO}/issues/1662#issuecomment-7234989350",
        ),
        "ref clinvar": tested(
            "2026-11-25",
            "test_annotation_downloads.py",
            "ClinVar resource preparation checked on fixtures.",
        ),
        "ref dbsnp": tested(
            "2026-11-25", "test_dbsnp.py", "dbSNP resource checks on fixture variants."
        ),
        "ref revel": tested(
            "2026-11-25",
            "test_annotation_downloads.py",
            "REVEL resource preparation checked on fixtures.",
        ),
        "ref phylop": tested(
            "2026-11-25",
            "test_annotation_downloads.py",
            "phyloP resource preparation checked on fixtures.",
        ),
        "ref gnomad": tested(
            "2026-11-25",
            "test_annotation_downloads.py",
            "gnomAD resource preparation checked on fixtures.",
        ),
        "ref spliceai": tested(
            "2026-11-25",
            "test_annotation_downloads.py",
            "SpliceAI resource preparation checked on fixtures.",
        ),
        "ref alphamissense": tested(
            "2026-11-25",
            "test_annotation_downloads.py",
            "AlphaMissense resource preparation checked on fixtures.",
        ),
        "ref pharmgkb": tested(
            "2026-11-25",
            "test_pharmgkb.py",
            "PharmGKB resource preparation checked on fixtures.",
        ),
        "ref cadd": tested(
            "2026-11-25",
            "test_annotation_downloads.py",
            "CADD resource preparation checked on fixtures.",
        ),
        "ref gerp": tested(
            "2026-11-25",
            "test_annotation_downloads.py",
            "GERP resource preparation checked on fixtures.",
        ),
        "ref bootstrap": tested(
            "2026-11-25",
            "test_ref_bootstrap_config.py",
            "Local resource bundle setup checked on fixtures.",
        ),
        "ref acmg-data": experimental(
            "2026-11-25",
            "Research resource preparation checked on fixtures; not a clinical resource qualification.",
            f"{REPO}/blob/main/tests/test_ref_acmg_data.py",
        ),
        "ref microarray-targets": tested(
            "2026-11-25",
            "test_microarray_targets.py",
            "Microarray target files and validation checked on fixtures.",
        ),
    },
    "reads": {
        "reads align": validated(
            "2026-11-25",
            "CPU/CUDA decoded-record parity on 5 million HG002 Illumina read pairs. The optional bonefish backend is Experimental.",
            ("Windows",),
            f"{REPO}/blob/main/docs/windows.md#wgse-bwa-and-optional-nvidia-cuda",
            f"{REPO}/blob/main/tests/test_alignment_commands.py",
        ),
        "reads realign": validated(
            "2026-11-25",
            "HG002 30× SNP/indel qualification and ONT CUDA parity on tested inputs. The optional bonefish backend is Experimental.",
            ("Linux", "Windows"),
            f"{REPO}/issues/1121#issuecomment-7160085047",
            f"{REPO}/issues/1122#issuecomment-7040247624",
            f"{REPO}/issues/1024#issuecomment-7046241211",
            f"{REPO}/blob/main/tests/test_realign.py",
        ),
        "reads basecall": experimental(
            "2026-11-25",
            "Dorado integration fixtures do not qualify basecalling accuracy.",
            f"{REPO}/blob/main/tests/test_basecall.py",
        ),
        "reads sort": tested(
            "2026-11-25",
            "test_bam_commands.py",
            "Sort order checked on fixture alignments.",
        ),
        "reads unsort": tested(
            "2026-11-25",
            "test_bam_commands.py",
            "BAM and CRAM sort-order headers are relabeled without changing any records.",
        ),
        "reads index": tested(
            "2026-11-25",
            "test_bam_commands.py",
            "Index creation checked on fixture alignments.",
        ),
        "reads unindex": tested(
            "2026-11-25",
            "test_bam_commands.py",
            "Index removal checked on fixture alignments.",
        ),
        "reads merge": tested(
            "2026-11-25",
            "test_bam_merge_runs.py",
            "Merge and publication checked on fixture alignments.",
        ),
        "reads split": tested(
            "2026-11-29",
            "test_fastq_sets.py",
            "Interleaved and mixed-run fixture FASTQs split by mate, lane and run.",
        ),
        "reads subset": tested(
            "2026-11-25",
            "test_extract_commands.py",
            "Read fraction and output checked on fixture BAMs.",
        ),
        "reads extract": tested(
            "2026-11-25",
            "test_extract_commands.py",
            "Preset, coordinate and BED extraction checked on fixture alignments.",
        ),
        "reads repair": tested(
            "2026-11-25",
            "test_repair_ftdna.py",
            "BAM repair checked on fixture records.",
        ),
        "reads archive": tested(
            "2026-11-25",
            "test_fastq_archive.py",
            "Byte-preserving FASTQ archive round trips on fixtures.",
        ),
        "reads restore": tested(
            "2026-11-25",
            "test_fastq_archive.py",
            "Archive integrity and byte-exact FASTQ restoration on fixtures.",
        ),
    },
    "pet-align": {
        "pet-align": tested(
            "2026-11-25",
            "test_pet_align.py",
            "Paired-end processing checked on fixture FASTQs.",
        ),
    },
    "vep": {
        "vep download": experimental(
            "2026-11-25",
            "Fixture resource acquisition does not qualify all upstream downloads.",
            f"{REPO}/blob/main/tests/test_vep_resources.py",
        ),
        "vep verify": tested(
            "2026-11-25",
            "test_vep_resources.py",
            "Local cache and resource checks on fixtures.",
        ),
        "vep delete": tested(
            "2026-11-25",
            "test_vep_resources.py",
            "Local cache deletion checked on fixtures.",
        ),
    },
    "analyze": {
        "analyze comprehensive": tested(
            "2026-11-25",
            "test_analyze_comprehensive.py",
            "Fixture workflow checks; external backends are not all qualified.",
        ),
        "analyze batch-gen": tested(
            "2026-11-25",
            "test_analyze_batch.py",
            "Local batch generation with fixture inputs.",
        ),
    },
    "sample": {
        "sample show": tested(
            "2026-11-25",
            "test_sample_workspace.py",
            "Local sample metadata lookup checked.",
        ),
        "sample set": tested(
            "2026-11-25",
            "test_sample_workspace.py",
            "Local sample metadata updates checked.",
        ),
        "sample unset": tested(
            "2026-11-25",
            "test_sample_workspace.py",
            "Local sample metadata removal checked.",
        ),
        "sample detect-sex": tested(
            "2026-12-16",
            "test_sample_detect_sex.py",
            "Fast local sex detection across BAM/CRAM, VCF, microarray raw and dFASTA checked.",
        ),
    },
    "mygenomes": {
        "mygenomes list": tested(
            "2026-12-03", "test_mygenomes.py", "Library listing checked."
        ),
        "mygenomes show": tested(
            "2026-12-03", "test_mygenomes.py", "Entry file listing checked."
        ),
        "mygenomes scan": tested(
            "2026-12-03", "test_mygenomes.py", "Grouping of lab folders checked."
        ),
        "mygenomes import": tested(
            "2026-12-03", "test_mygenomes.py", "Applying edited plans checked."
        ),
        "mygenomes add": tested(
            "2026-12-03", "test_mygenomes.py", "Adding files and entries checked."
        ),
        "mygenomes remove": tested(
            "2026-12-03", "test_mygenomes.py", "Removing files and entries checked."
        ),
        "mygenomes set": tested(
            "2026-12-03", "test_mygenomes.py", "Entry changes checked."
        ),
        "mygenomes migrate": tested(
            "2026-12-03",
            "test_mygenomes.py",
            "One-time manifest and job-record migration checked.",
        ),
    },
    "sign": {
        "sign create": tested(
            "2026-11-25",
            "test_sign.py",
            "Fixture signatures created and checked with ssh-keygen.",
        ),
        "sign verify": tested(
            "2026-11-25",
            "test_sign.py",
            "Verification and tamper detection checked on fixture signatures.",
        ),
    },
    "methylation": {
        "methylation pileup": tested(
            "2026-11-25",
            "test_methylation.py",
            "modkit output and tag handling checked on fixture reads.",
        ),
        "methylation regions": validated(
            "2026-11-25",
            "HG002 promoter/island BGZF–Parquet parity and chr21 HP checks; not whole-genome read-level phasing validation.",
            ("macOS",),
            f"{REPO}/issues/1293#issuecomment-7169747432",
            f"{REPO}/blob/main/tests/test_methylation_regions.py",
        ),
    },
    "report": {
        "report": tested(
            "2026-11-25",
            "test_personal_report.py",
            "Report findings and limitations checked on fixture VCFs; not clinical validation.",
        ),
    },
    "lookup": {
        "lookup": tested(
            "2026-11-25",
            "test_lookup.py",
            "Site evidence states checked on fixtures, including real bcftools gVCF output.",
        ),
    },
    "report-delta": {
        "report-delta": tested(
            "2026-11-25",
            "test_release_recheck_delta.py",
            "Differences checked on paired fixture reports.",
        ),
    },
    "report-issue": {
        "report-issue": tested(
            "2026-11-25",
            "test_report_issue.py",
            "Report content and redaction checked against fixture logs and manifests.",
        ),
    },
    "serve": {
        "serve": tested(
            "2026-12-12",
            "test_serve_go_engine.py",
            "Native Go wgsextractd HTTP/MCP server and Python worker jobs checked on fixture inputs.",
        ),
    },
}


def _group_levels(group: str) -> Mapping[str, Certification]:
    if group in GROUP_CERTIFICATIONS:
        return GROUP_CERTIFICATIONS[group]
    return BUILTIN_CERTIFICATIONS


def command_certification(path: str) -> Certification:
    return _group_levels(path.partition(" ")[0])[path]


def find_certification(path: str) -> Certification | None:
    return _group_levels(path.partition(" ")[0]).get(path)


def certification_paths() -> Iterator[str]:
    yield from BUILTIN_CERTIFICATIONS
    for group in GROUP_CERTIFICATIONS.values():
        yield from group


def record_certification(result: CommandResult, path: str) -> None:
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.settings_schema import SETTINGS

    # Internal/non-command result producers do not have registration metadata.
    if (certification := find_certification(path)) is None:
        return
    result.certification = certification.level.value
    if certification.level in {
        CertificationLevel.TESTED,
        CertificationLevel.EXPERIMENTAL,
    } and settings.get(
        "certification_notices", SETTINGS["certification_notices"].default
    ):
        logging.info(
            "%s: %s certification. %s",
            path,
            certification.level.value,
            LEVEL_CRITERIA[certification.level],
        )
