package classic

import (
	"errors"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

var refDataProvenance = map[string]Provenance{
	"haplogrep-trees": {
		Summary:      "Every pinned Haplogrep 3 mitochondrial tree — PhyloTree 17 Forensic Update, PhyloTree 17 and FamilyTreeDNA Mitotree — so mtDNA haplogroups can be called on any or all trees.",
		Source:       "https://github.com/genepi/haplogrep3",
		Organization: "Institute of Genetic Epidemiology (Innsbruck), PhyloTree, and FamilyTreeDNA",
		License:      "Tree-dependent upstream terms: PhyloTree modules (MIT + bundled annotation terms); FamilyTreeDNA Mitotree (CC-BY-NC-ND-4.0, non-commercial use only).",
	},
	"yleaf-tables": {
		Summary:      "Every built-in Yleaf Y-DNA tree — YFull YTree, FamilyTreeDNA and ISOGG — with Yleaf's prediction tables and marker positions for all builds, so Y haplogroups can be called on any or all trees.",
		Source:       "https://github.com/WGSExtract/wgsextract-cli/releases/tag/yleaf-data-v4.1.9",
		Organization: "Yleaf (Erasmus MC), YFull YTree, YBrowse / YSEQ, FamilyTreeDNA and ISOGG",
		License:      "Mixed upstream terms: YFull YTree 14.06.0 (CC-BY-4.0), YBrowse positions (CC-BY-SA); FamilyTreeDNA and ISOGG trees have no published licence (non-commercial use only).",
	},
	"bootstrap": {
		Summary:      "Required core reference support files: liftover chains, exome BEDs, N-count tables, cytobands, and gene maps.",
		Source:       "https://github.com/WGSExtract/wgsextract-cli",
		Organization: "WGS Extract (compiling Ensembl and T2T liftOver chains and vendor chip templates)",
		License:      "Mixed component terms: Ensembl chains have no restrictions on use and the T2T chains are CC0; vendor templates remain subject to their original sources.",
	},
	"gene-map": {
		Summary:      "RefSeq gene-to-coordinate maps (GRCh37 & GRCh38) for VCF/BAM gene filtering and Genome Viewer gene search.",
		Source:       "https://www.ncbi.nlm.nih.gov/refseq/ (via https://genome.ucsc.edu/)",
		Organization: "NCBI / UCSC Genomics Institute",
		License:      "Public domain / unrestricted data use (NCBI molecular data & UCSC database terms); credit NCBI RefSeq and UCSC.",
	},
	"dbsnp": {
		Summary:      "NCBI dbSNP b151 common human SNPs (~37M rsIDs per build) plus offline SQLite rsID lookup index.",
		Source:       "https://www.ncbi.nlm.nih.gov/snp/",
		Organization: "National Center for Biotechnology Information (NCBI / NIH)",
		License:      "Public domain (US government work); free for any use with attribution to NCBI dbSNP.",
	},
	"dbsnp-hg38": {
		Summary:      "Common human rsIDs from NCBI dbSNP 157 for GRCh38 (~44M variants), with a SQLite index for offline rsID search.",
		Source:       "https://github.com/WGSExtract/wgsextract-cli/releases/tag/dbsnp-157-common-1",
		Organization: "National Center for Biotechnology Information (NCBI / NIH); subset built by WGS Extract",
		License:      "Public domain (US government work); free for any use with attribution to NCBI dbSNP.",
	},
	"dbsnp-hg19": {
		Summary:      "Common human rsIDs from NCBI dbSNP 157 for GRCh37 (~43M variants), with a SQLite index for offline rsID search.",
		Source:       "https://github.com/WGSExtract/wgsextract-cli/releases/tag/dbsnp-157-common-1",
		Organization: "National Center for Biotechnology Information (NCBI / NIH); subset built by WGS Extract",
		License:      "Public domain (US government work); free for any use with attribution to NCBI dbSNP.",
	},
	"dbsnp-t2t": {
		Summary:      "Common human rsIDs from NCBI dbSNP 157 for T2T-CHM13 (~42M variants), with a SQLite index for offline rsID search. Converted from GRCh38 by WGS Extract; not an NCBI release.",
		Source:       "https://github.com/WGSExtract/wgsextract-cli/releases/tag/dbsnp-157-common-3",
		Organization: "National Center for Biotechnology Information (NCBI / NIH); subset built by WGS Extract",
		License:      "Public domain (US government work); free for any use with attribution to NCBI dbSNP.",
	},
	"cytobands-hg38": {
		Summary:      "UCSC GRCh38 chromosome banding table for the Genome Viewer ideogram.",
		Source:       "https://genome.ucsc.edu/",
		Organization: "UCSC Genomics Institute",
		License:      "Free for any purpose under UCSC download terms (data only, not Genome Browser software); credit UCSC.",
	},
	"cytobands-hg19": {
		Summary:      "UCSC GRCh37 chromosome banding table for the Genome Viewer ideogram.",
		Source:       "https://genome.ucsc.edu/",
		Organization: "UCSC Genomics Institute",
		License:      "Free for any purpose under UCSC download terms (data only, not Genome Browser software); credit UCSC.",
	},
	"annotation-vcf": {
		Summary:      "Genome-wide GRCh37 and GRCh38 SNP target files built locally from the bootstrap chip templates.",
		Source:       "https://github.com/WGSExtract/wgsextract-cli",
		Organization: "WGS Extract",
		License:      "Built locally from the Library Bootstrap chip templates; subject to the underlying template terms.",
	},
	"aadr-2m": {
		Summary:      "Allen Ancient DNA Resource (AADR) v66.p1 SNP marker metadata package (HO, 1240K, and 2M panels) for ancient DNA export.",
		Source:       "https://github.com/WGSExtract/wgsextract-cli/releases/tag/aadr-v66.p1-1",
		Organization: "David Reich Lab, Harvard Medical School",
		License:      "CC0 1.0 (Public Domain Dedication); free for any use, citation of AADR recommended.",
	},
	"ancestry-reference": {
		Summary:      "Ancestral Roots (admixture calculator) reference from HGDP + 1000 Genomes: 187,417 LD-pruned SNPs with component allele frequencies at K=7 and K=12, and a reference PCA.",
		Source:       "https://doi.org/10.1101/gr.278378.123",
		Organization: "gnomAD v3.1 HGDP + 1KG (Broad Institute); components trained by WGS Extract",
		License:      "CC0 1.0 (Public Domain Dedication); free for any use.",
	},
	"pgs-reference": {
		Summary:      "Polygenic Score (PGS / PRS) ancestry-adjusted percentile calibration reference (HGDP + 1000 Genomes) and pre-fetched GRCh38 PGS Catalog weight files for the 11 curated traits.",
		Source:       "https://www.pgscatalog.org/",
		Organization: "PGS Catalog (EMBL-EBI / University of Cambridge) & gnomAD v3.1 HGDP + 1KG",
		License:      "Calibration reference is CC0 1.0; individual PGS Catalog weight files carry their respective authors' licenses.",
	},
	"ybrowse": {
		Summary:      "Sites-only GRCh38 Y-chromosome SNP names and haplogroup marker annotations (updated daily upstream).",
		Source:       "https://ybrowse.org/",
		Organization: "Thomas Krahn / YSEQ",
		License:      "CC BY-SA (Thomas Krahn, YSEQ); attribution required, share-alike if adapted or redistributed.",
	},
	"vep": {
		Summary:      "Local Ensembl VEP / vep-rs transcript cache for offline variant consequence annotation.",
		Source:       "https://www.ensembl.org/info/docs/tools/vep/",
		Organization: "EMBL-EBI / Ensembl",
		License:      "Open data without restriction under Ensembl's data disclaimer (VEP software is Apache-2.0); credit Ensembl.",
	},
	"spliceai": {
		Summary:      "Precomputed SpliceAI splicing impact scores for GRCh38 MANE Select SNVs.",
		Source:       "https://github.com/Illumina/SpliceAI",
		Organization: "Illumina, Inc.",
		License:      "CC BY-NC (academic, personal, and non-profit use only); commercial use requires an Illumina license.",
	},
	"alphamissense": {
		Summary:      "AlphaMissense missense variant pathogenicity scores for GRCh37 and GRCh38 (not validated for clinical use).",
		Source:       "https://github.com/google-deepmind/alphamissense",
		Organization: "Google DeepMind",
		License:      "CC BY 4.0 (relicensed from CC BY-NC-SA 4.0 in Mar 2024); free to use with attribution to DeepMind / Cheng et al.",
	},
	"pharmgkb": {
		Summary:      "Clinical pharmacogenomic variant-drug annotations.",
		Source:       "https://www.clinpgx.org/ (formerly https://www.pharmgkb.org/)",
		Organization: "ClinPGx / PharmGKB (Stanford University / NIH)",
		License:      "CC BY-SA 4.0 with research/no-sale restrictions (no commercial resale without permission); attribution required.",
	},
	"clinvar": {
		Summary:      "ClinVar clinical significance and disease assertions (GRCh37 & GRCh38).",
		Source:       "https://www.ncbi.nlm.nih.gov/clinvar/",
		Organization: "National Center for Biotechnology Information (NCBI / NIH)",
		License:      "Public domain / no restrictions on use or distribution; credit NCBI ClinVar.",
	},
	"revel": {
		Summary:      "REVEL v1.3 ensemble missense pathogenicity scores (GRCh37 & GRCh38).",
		Source:       "https://sites.google.com/site/revelgenomics/",
		Organization: "Stanford University (Ioannidis et al.)",
		License:      "Free for non-commercial / academic use; commercial users must contact the authors for a license.",
	},
	"gnomad": {
		Summary:      "gnomAD population allele frequencies (v2.1.1 / v4.1) and Genome Viewer track.",
		Source:       "https://gnomad.broadinstitute.org/",
		Organization: "Broad Institute of MIT and Harvard (gnomAD Consortium)",
		License:      "CC0 (primary allele frequency data); acknowledge gnomAD and do not attempt to reidentify participants.",
	},
	"cadd": {
		Summary:      "CADD v1.7 whole-genome deleteriousness scores for SNVs and indels (GRCh37 & GRCh38).",
		Source:       "https://cadd.gs.washington.edu/",
		Organization: "University of Washington / Berlin Institute of Health (BIH)",
		License:      "Free for non-commercial / academic use; commercial use requires a license from the University of Washington.",
	},
	"gerp": {
		Summary:      "GERP++ evolutionary conservation Rejected Substitution (RS) scores (bigWig).",
		Source:       "https://www.ensembl.org/ (GRCh38) & https://genome.ucsc.edu/ (GRCh37)",
		Organization: "EMBL-EBI Ensembl Compara (GRCh38) / Stanford Sidow Lab via UCSC (GRCh37)",
		License:      "GRCh38: open Ensembl data with attribution; GRCh37: academic/research track via UCSC (check original terms for commercial use).",
	},
	"phylop": {
		Summary:      "PhyloP 100-way vertebrate evolutionary conservation scores (bigWig).",
		Source:       "https://genome.ucsc.edu/",
		Organization: "UCSC Genomics Institute / Cornell Siepel Lab & Gladstone Pollard Lab",
		License:      "Free for public use under UCSC download terms; credit UCSC, Pollard, and Siepel.",
	},
}

func referenceDataTooltip(id, fallbackSummary string) string {
	if meta, ok := refDataProvenance[id]; ok {
		return FormatProvenanceTooltip(meta)
	}
	return FormatProvenanceTooltip(Provenance{Summary: fallbackSummary})
}

type refDataRowSpec struct {
	id              string
	name            string
	installed       bool
	updateAvailable bool
	tags            []map[string]any
	version         string
	build           string
	usedFor         string
	downloadSize    string
	installedBytes  int64
	tooltip         string
	advancedOnly    bool
	extraValues     map[string]any
}

func buildRefDataRow(spec refDataRowSpec) map[string]any {
	diskSize := ""
	if spec.installed {
		diskSize = FormatDiskBytes(float64(spec.installedBytes), false)
	}
	sizeVal := diskSize
	if sizeVal == "" {
		sizeVal = spec.downloadSize
	}
	status := "missing"
	if spec.installed {
		if spec.updateAvailable {
			status = "update-available"
		} else {
			status = "installed"
		}
	}
	tags := spec.tags
	if tags == nil {
		tags = []map[string]any{}
	}
	values := map[string]any{
		"name":    spec.name,
		"version": spec.version,
		"build":   spec.build,
		"usedFor": spec.usedFor,
		"size":    sizeVal,
	}
	for k, v := range spec.extraValues {
		values[k] = v
	}
	row := map[string]any{
		"id":      spec.id,
		"title":   spec.name,
		"status":  status,
		"tags":    tags,
		"tooltip": referenceDataTooltip(spec.id, spec.tooltip),
		"values":  values,
	}
	if spec.advancedOnly {
		row["advancedOnly"] = true
	}
	return row
}

func dbsnpRow(entry map[string]any, build, name, shortBuild, count, downloadSize string) map[string]any {
	vcf := asString(entry["vcf"])
	tbi := ""
	if vcf != "" {
		tbi = vcf + ".tbi"
	}
	version := "157 (" + count + " variants)"
	updateAvailable := entry["updateAvailable"] == true
	if installed := asString(entry["installedRelease"]); updateAvailable && installed != "" {
		version = installed + " / 157"
	}
	return buildRefDataRow(refDataRowSpec{
		id:              "dbsnp-" + build,
		name:            "dbSNP Common rsIDs (" + name + ")",
		installed:       isTruthy(entry["installed"]),
		updateAvailable: updateAvailable,
		tags:            []map[string]any{makeTag("viewer", "Viewer", "secondary")},
		version:         version,
		build:           shortBuild,
		usedFor:         "IGV dbSNP track & offline rsID search (" + name + ")",
		downloadSize:    downloadSize,
		installedBytes:  sumFilePaths([]string{vcf, tbi, asString(entry["rsidIndex"])}),
	})
}

// ReferenceDataItems maps `wgsextract --json ref status` into rows, storage facts,
// and displayPaths for the Reference Data table, matching
// gui/examples/WGSExtract/transforms/reference-data.mjs.
func ReferenceDataItems(doc map[string]any) (map[string]any, error) {
	if doc == nil {
		return nil, errors.New("wgsextract ref status returned no reference library details.")
	}
	details := asMap(doc["details"])
	refLib := asMap(details["referenceLibrary"])
	refRoot, ok := refLib["path"].(string)
	if details == nil || !ok {
		return nil, errors.New("wgsextract ref status returned no reference library details.")
	}

	var confinedRef *confined.Reader
	if !isUnsafeFSPath(refRoot) {
		if r, err := confined.OpenRoot(refRoot); err == nil {
			confinedRef = r
			defer confinedRef.Close()
		}
	}

	annotations := asMap(details["annotations"])
	vep := asMap(details["vepCache"])
	dbsnp := asMap(details["dbsnp"])

	rawVepVersions := asSlice(vep["versions"])
	vepVersions := make([]string, 0, len(rawVepVersions))
	for _, v := range rawVepVersions {
		vepVersions = append(vepVersions, asScalarString(v))
	}

	bootstrap := asMap(details["bootstrap"])
	installedVersion := ""
	if v := asString(bootstrap["installedVersion"]); v != "" {
		installedVersion = "v" + v
	}
	availableVersion := ""
	if v := asString(bootstrap["availableVersion"]); v != "" {
		availableVersion = "v" + v
	}
	bootstrapInstalled := isTruthy(bootstrap["installed"])
	bootstrapVersion := "—"
	if bootstrapInstalled && availableVersion != "" && installedVersion != availableVersion {
		left := installedVersion
		if left == "" {
			left = "—"
		}
		bootstrapVersion = left + " / " + availableVersion
	} else if installedVersion != "" {
		bootstrapVersion = installedVersion
	} else if availableVersion != "" {
		bootstrapVersion = availableVersion
	}

	bootstrapSize := "—"
	if dlBytes, hasDL := asFiniteFloat64(bootstrap["downloadBytes"]); hasDL && dlBytes > 0 {
		bootstrapSize = formatFixed(dlBytes/(1024*1024), 1) + " MiB"
	}

	dbsnpHG38 := asMap(dbsnp["hg38"])
	dbsnpHG19 := asMap(dbsnp["hg19"])
	dbsnpT2T := asMap(dbsnp["t2t"])
	dbsnpFiles := func(m map[string]any) int64 {
		vcf := asString(m["vcf"])
		tbi := ""
		if vcf != "" {
			tbi = vcf + ".tbi"
		}
		return sumFilePaths([]string{vcf, tbi, asString(m["rsidIndex"])})
	}

	vepVersionStr := "v116"
	if len(vepVersions) > 0 {
		vepVersionStr = strings.Join(vepVersions, ", ")
	}

	dbsnpHG38Installed := isTruthy(dbsnpHG38["installed"])
	dbsnpHG19Installed := isTruthy(dbsnpHG19["installed"])
	dbsnpT2TInstalled := isTruthy(dbsnpT2T["installed"])
	dbsnpHG38Bytes := dbsnpFiles(dbsnpHG38)
	dbsnpHG19Bytes := dbsnpFiles(dbsnpHG19)
	dbsnpT2TBytes := dbsnpFiles(dbsnpT2T)
	dbsnpSizeFor := func(installed bool, b int64, fallback string) string {
		if installed {
			if formatted := FormatDiskBytes(float64(b), false); formatted != "" {
				return formatted
			}
		}
		return fallback
	}
	dbsnpStatusFor := func(m map[string]any, installed bool) string {
		if installed {
			if m["updateAvailable"] == true {
				return "update-available"
			}
			return "installed"
		}
		return "missing"
	}
	dbsnpVersionFor := func(m map[string]any, count string) string {
		avail := asString(m["availableRelease"])
		if avail == "" {
			avail = "b157"
		}
		inst := asString(m["installedRelease"])
		if m["updateAvailable"] == true && inst != "" && inst != avail {
			return inst + " / " + avail
		}
		if inst != "" {
			return inst + " (" + count + ")"
		}
		return avail + " (" + count + ")"
	}
	dbsnpHG38Update := dbsnpHG38Installed && dbsnpHG38["updateAvailable"] == true
	dbsnpHG19Update := dbsnpHG19Installed && dbsnpHG19["updateAvailable"] == true
	dbsnpT2TUpdate := dbsnpT2TInstalled && dbsnpT2T["updateAvailable"] == true

	var rows []map[string]any
	rows = append(rows, buildRefDataRow(refDataRowSpec{
		id:              "bootstrap",
		name:            "Library Bootstrap",
		installed:       bootstrapInstalled,
		updateAvailable: bootstrap["updateAvailable"] == true,
		version:         bootstrapVersion,
		build:           "All",
		usedFor:         "Liftover chains, exome BEDs, N-counts, cytobands, gene maps",
		downloadSize:    bootstrapSize,
		tooltip:         "Required core reference support files: liftover chains, exome BEDs, N-count tables, cytobands, and gene maps.",
	}))
	dbsnpAllSame := dbsnpHG38Installed == dbsnpHG19Installed && dbsnpHG19Installed == dbsnpT2TInstalled
	if !dbsnpAllSame {
		rows = append(rows,
			buildRefDataRow(refDataRowSpec{
				id:              "dbsnp-hg38",
				name:            "dbSNP Common rsIDs (Build 38)",
				installed:       dbsnpHG38Installed,
				updateAvailable: dbsnpHG38Update,
				tags:            []map[string]any{makeTag("viewer", "Viewer", "secondary")},
				version:         dbsnpVersionFor(dbsnpHG38, "~44M SNPs"),
				build:           "38",
				usedFor:         "IGV dbSNP track & offline rsID search (GRCh38)",
				downloadSize:    "~460 MB",
				installedBytes:  dbsnpHG38Bytes,
				tooltip:         "NCBI dbSNP b157 GRCh38 common human SNPs (~44M rsIDs) plus offline SQLite lookup index for the Genome Viewer.",
				extraValues:     map[string]any{"split_dataset": "dbsnp", "split_build": "hg38"},
			}),
			buildRefDataRow(refDataRowSpec{
				id:              "dbsnp-hg19",
				name:            "dbSNP Common rsIDs (Build 37)",
				installed:       dbsnpHG19Installed,
				updateAvailable: dbsnpHG19Update,
				tags:            []map[string]any{makeTag("viewer", "Viewer", "secondary")},
				version:         dbsnpVersionFor(dbsnpHG19, "~43M SNPs"),
				build:           "37",
				usedFor:         "IGV dbSNP track & offline rsID search (GRCh37)",
				downloadSize:    "~450 MB",
				installedBytes:  dbsnpHG19Bytes,
				tooltip:         "NCBI dbSNP b157 GRCh37 common human SNPs (~43M rsIDs) plus offline SQLite lookup index for the Genome Viewer.",
				extraValues:     map[string]any{"split_dataset": "dbsnp", "split_build": "hg19"},
			}),
			buildRefDataRow(refDataRowSpec{
				id:              "dbsnp-t2t",
				name:            "dbSNP Common rsIDs (T2T)",
				installed:       dbsnpT2TInstalled,
				updateAvailable: dbsnpT2TUpdate,
				tags:            []map[string]any{makeTag("viewer", "Viewer", "secondary")},
				version:         dbsnpVersionFor(dbsnpT2T, "~42M SNPs"),
				build:           "T2T",
				usedFor:         "IGV dbSNP track & offline rsID search (T2T-CHM13)",
				downloadSize:    "~430 MB",
				installedBytes:  dbsnpT2TBytes,
				tooltip:         "NCBI dbSNP b157 T2T-CHM13 common human SNPs (~42M rsIDs) plus offline SQLite lookup index for the Genome Viewer.",
				extraValues:     map[string]any{"split_dataset": "dbsnp", "split_build": "t2t"},
			}),
		)
	} else {
		rows = append(rows, buildRefDataRow(refDataRowSpec{
			id:              "dbsnp",
			name:            "dbSNP Common rsIDs",
			installed:       dbsnpHG38Installed && dbsnpHG19Installed && dbsnpT2TInstalled,
			updateAvailable: dbsnpHG38Update || dbsnpHG19Update || dbsnpT2TUpdate,
			tags:            []map[string]any{makeTag("viewer", "Viewer", "secondary")},
			version:         dbsnpVersionFor(dbsnpHG38, "~43M SNPs"),
			build:           "37 / 38 / T2T",
			usedFor:         "IGV dbSNP track & offline rsID search",
			downloadSize:    "~450 MB / build",
			installedBytes:  dbsnpHG38Bytes + dbsnpHG19Bytes + dbsnpT2TBytes,
			tooltip:         "NCBI dbSNP b157 common human SNPs (~43M rsIDs per build) plus offline SQLite lookup index for the Genome Viewer.",
			extraValues: map[string]any{
				"status_hg38": dbsnpStatusFor(dbsnpHG38, dbsnpHG38Installed),
				"status_hg19": dbsnpStatusFor(dbsnpHG19, dbsnpHG19Installed),
				"status_t2t":  dbsnpStatusFor(dbsnpT2T, dbsnpT2TInstalled),
				"size_hg38":   dbsnpSizeFor(dbsnpHG38Installed, dbsnpHG38Bytes, "~460 MB"),
				"size_hg19":   dbsnpSizeFor(dbsnpHG19Installed, dbsnpHG19Bytes, "~450 MB"),
				"size_t2t":    dbsnpSizeFor(dbsnpT2TInstalled, dbsnpT2TBytes, "~430 MB"),
			},
		}))
	}
	rows = append(rows,
		buildRefDataRow(refDataRowSpec{
			id:              "annotation-vcf",
			name:            "Microarray Templates & Targets",
			installed:       isTruthy(asMap(details["annotationVcf"])["installed"]) && (details["aadr"] == nil || isTruthy(asMap(details["aadr"])["installed"])),
			updateAvailable: isTruthy(asMap(details["annotationVcf"])["updateAvailable"]) || isTruthy(asMap(details["aadr"])["updateAvailable"]),
			version:         "Chip templates, targets & AADR v66.p1",
			build:           "37 / 38 / T2T",
			usedFor:         "Microarray RAW export, AADR (HO/1240K/2M), & VCF annotation (pre-installed; removable)",
			downloadSize:    "~315 MB",
			installedBytes:  RecursiveDirectoryBytes(filepath.Join(refRoot, "microarray"), nil) + sumAadrBytes(asMap(details["aadr"])),
			tooltip:         "Vendor microarray chip templates, genome-wide SNP targets, and AADR ancient DNA panels (HO, 1240K, 2M); pre-installed with bootstrap and removable to save ~570 MB.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:              "ancestry-reference",
			name:            "Ancestral Roots Reference (HGDP + 1KG)",
			installed:       isTruthy(asMap(details["ancestry"])["installed"]),
			updateAvailable: isTruthy(asMap(details["ancestry"])["updateAvailable"]),
			version:         packVersion(asMap(details["ancestry"]), "v1 (K=7, K=12)"),
			build:           "37 / 38 / T2T",
			usedFor:         "Ancestral Roots & polygenic score percentiles",
			downloadSize:    "~16 MB",
			installedBytes:  sumFilePaths([]string{asString(asMap(details["ancestry"])["file"])}),
			tooltip:         "Hash-pinned HGDP + 1000 Genomes reference that Ancestral Roots, an admixture calculator (ancestry admixture), needs.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:             "pgs-reference",
			name:           "Polygenic Score Reference & Curated Traits",
			installed:      isTruthy(asMap(details["pgs"])["installed"]),
			version:        "v2 (11 curated traits)",
			build:          "38",
			usedFor:        "Polygenic scores (PGS / PRS) & ancestry-adjusted percentiles",
			downloadSize:   "~50 MB",
			installedBytes: RecursiveDirectoryBytes(asString(asMap(details["pgs"])["file"]), nil),
			tooltip:        "HGDP + 1000 Genomes percentile calibration reference and pre-fetched GRCh38 PGS Catalog weights for the 11 curated traits.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:              "ybrowse",
			name:            "yBrowse Y-SNPs",
			installed:       isTruthy(asMap(details["ybrowse"])["installed"]),
			updateAvailable: isTruthy(asMap(details["ybrowse"])["updateAvailable"]),
			version:         packVersion(asMap(details["ybrowse"]), "GRCh38 snapshot"),
			build:           "38",
			usedFor:         "Y-chromosome SNP names & extraction",
			downloadSize:    "~25 MB",
			installedBytes:  shallowDirectoryBytes(asString(asMap(details["ybrowse"])["file"])),
			tooltip:         "Verified sites-only GRCh38 yBrowse Y-SNP reference snapshot.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:           "vep",
			name:         "VEP Cache",
			installed:    len(vepVersions) > 0,
			version:      vepVersionStr,
			build:        "37 / 38",
			usedFor:      "Variant effect prediction (VEP)",
			downloadSize: "~12–20 GB",
			tooltip:      "Local Ensembl VEP / vep-rs transcript cache for offline variant consequence annotation.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:              "spliceai",
			name:            "SpliceAI Scores",
			installed:       isTruthy(asMap(details["spliceai"])["installed"]),
			updateAvailable: isTruthy(asMap(details["spliceai"])["updateAvailable"]),
			version:         packVersion(asMap(details["spliceai"]), "v1.4 MANE"),
			build:           "38",
			usedFor:         "Splicing impact annotation",
			downloadSize:    "~1.4 GB",
			installedBytes:  sumWithIndex(asString(asMap(details["spliceai"])["file"])),
			tooltip:         "Precomputed SpliceAI scores for GRCh38 MANE Select SNVs (academic/non-profit terms).",
		}),
		buildRefDataRow(refDataRowSpec{
			id:              "alphamissense",
			name:            "AlphaMissense Scores",
			installed:       isTruthy(asMap(details["alphamissense"])["installed"]),
			updateAvailable: isTruthy(asMap(details["alphamissense"])["updateAvailable"]),
			version:         packVersion(asMap(details["alphamissense"]), "v1"),
			build:           "37 / 38",
			usedFor:         "Missense pathogenicity scores",
			downloadSize:    "~1.2 GB",
			installedBytes:  sumWithIndex(asString(asMap(details["alphamissense"])["file"])),
			tooltip:         "AlphaMissense missense variant pathogenicity scores for GRCh37 and GRCh38.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:              "pharmgkb",
			name:            "PharmGKB Annotations",
			installed:       isTruthy(asMap(details["pharmgkb"])["installed"]),
			updateAvailable: isTruthy(asMap(details["pharmgkb"])["updateAvailable"]),
			version:         packVersion(asMap(details["pharmgkb"]), "Latest"),
			build:           "38",
			usedFor:         "Pharmacogenomic variant annotation",
			downloadSize:    "~15 MB",
			installedBytes:  sumWithIndex(asString(asMap(details["pharmgkb"])["file"])),
			tooltip:         "PharmGKB clinical pharmacogenomic annotations.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:              "yleaf-tables",
			installed:       isTruthy(asMap(details["yleaf"])["installed"]),
			updateAvailable: isTruthy(asMap(details["yleaf"])["updateAvailable"]),
			installedBytes:  shallowDirectoryBytes(asString(asMap(details["yleaf"])["file"])),
			name:            "Yleaf Y-DNA Trees",
			build:           "37 / 38 / T2T",
			usedFor:         "Y-DNA haplogroups (all trees)",
			downloadSize:    "~170 MB",
			tooltip:         "Every built-in Yleaf Y-DNA tree (YFull, FamilyTreeDNA, ISOGG) with its prediction and marker tables for all builds.",
			version:         packVersion(asMap(details["yleaf"]), "YFull 14.06, FTDNA, ISOGG"),
		}),
		buildRefDataRow(refDataRowSpec{
			id:              "haplogrep-trees",
			installed:       isTruthy(asMap(details["haplogrep"])["installed"]),
			updateAvailable: isTruthy(asMap(details["haplogrep"])["updateAvailable"]),
			installedBytes:  shallowDirectoryBytes(asString(asMap(details["haplogrep"])["file"])),
			name:            "Haplogrep Mito Trees",
			build:           "mtDNA",
			usedFor:         "mtDNA haplogroups (all trees)",
			downloadSize:    "~25 MB",
			tooltip:         "Every pinned Haplogrep 3 mitochondrial tree (PhyloTree 17 Forensic Update, PhyloTree 17, FamilyTreeDNA Mitotree).",
			version:         packVersion(asMap(details["haplogrep"]), "PhyloTree 17 FU, PhyloTree 17, FTDNA Mitotree"),
		}),
		// Advanced annotation resources
		buildAnnotationRow("clinvar", "ClinVar", asMap(annotations["clinvar"]), "Latest (NCBI)", "37 / 38", "Clinical significance & IGV track", "~200 MB"),
		buildAnnotationRow("revel", "REVEL", asMap(annotations["revel"]), "v1.3", "37 / 38", "Missense pathogenicity scores", "~2.5 GB"),
	)
	rows = append(rows, buildGnomadRows(asMap(annotations["gnomad"]), asMap(details["gnomadReleases"]))...)
	rows = append(rows, buildAnnotationRows("cadd", "CADD", asMap(annotations["cadd"]), "v1.7", "37 / 38", "Whole-genome deleteriousness scores", "~85 GB / build")...)
	rows = append(rows, buildAnnotationRows("gerp", "GERP++", asMap(annotations["gerp"]), "RS (bigWig)", "37 / 38", "Evolutionary conservation & IGV track", "~10 GB / build")...)
	rows = append(rows, buildAnnotationRows("phylop", "PhyloP", asMap(annotations["phylop"]), "100-way (bigWig)", "37 / 38", "Evolutionary conservation & IGV track", "~10 GB / build")...)

	sort.SliceStable(rows, func(i, j int) bool {
		mi := 0
		if rows[i]["status"] == "missing" {
			mi = 1
		}
		mj := 0
		if rows[j]["status"] == "missing" {
			mj = 1
		}
		if mi != mj {
			return mi < mj
		}
		return compareEnBase(asString(rows[i]["title"]), asString(rows[j]["title"])) < 0
	})

	genomesRoot := filepath.Join(refRoot, "genomes")
	if rgl := asMap(details["referenceGenomeLibrary"]); rgl != nil {
		if p := strings.TrimSpace(asString(rgl["path"])); p != "" {
			genomesRoot = p
		}
	}
	storageBytes := RecursiveDirectoryBytes(refRoot, &DiskUsageOptions{
		ExcludePaths: []string{genomesRoot, filepath.Join(refRoot, "jartools")},
	})
	facts := []map[string]any{
		{"label": "Storage used", "value": FormatDiskBytes(float64(storageBytes), true)},
	}
	return map[string]any{
		"items":        rows,
		"facts":        facts,
		"displayPaths": map[string]any{"ref_path": refRoot},
	}, nil
}

func buildAnnotationRows(id, name string, buildsMap map[string]any, version, build, usedFor, downloadSize string) []map[string]any {
	var tags []map[string]any
	if id == "clinvar" || id == "gnomad" || id == "gerp" || id == "phylop" {
		tags = []map[string]any{makeTag("viewer", "Viewer", "secondary")}
	}
	if id == "cadd" || id == "gerp" || id == "phylop" {
		hg38 := asMap(buildsMap["hg38"])
		hg19 := asMap(buildsMap["hg19"])
		hg38Installed := hg38 != nil && isTruthy(hg38["installed"])
		hg19Installed := hg19 != nil && isTruthy(hg19["installed"])
		if hg38Installed != hg19Installed {
			singleSize := strings.TrimSpace(strings.ReplaceAll(downloadSize, "/ build", ""))
			hg38Bytes := int64(0)
			if hg38 != nil {
				hg38Bytes = sumWithIndex(asString(hg38["file"]))
			}
			hg19Bytes := int64(0)
			if hg19 != nil {
				hg19Bytes = sumWithIndex(asString(hg19["file"]))
			}
			return []map[string]any{
				buildRefDataRow(refDataRowSpec{
					id:             id + "-hg38",
					name:           name + " (Build 38)",
					installed:      hg38Installed,
					tags:           tags,
					version:        version,
					build:          "38",
					usedFor:        usedFor,
					downloadSize:   singleSize,
					installedBytes: hg38Bytes,
					tooltip:        referenceDataTooltip(id, name+" ("+version+") — "+usedFor+"."),
					advancedOnly:   true,
					extraValues:    map[string]any{"split_dataset": id, "split_build": "hg38"},
				}),
				buildRefDataRow(refDataRowSpec{
					id:             id + "-hg19",
					name:           name + " (Build 37)",
					installed:      hg19Installed,
					tags:           tags,
					version:        version,
					build:          "37",
					usedFor:        usedFor,
					downloadSize:   singleSize,
					installedBytes: hg19Bytes,
					tooltip:        referenceDataTooltip(id, name+" ("+version+") — "+usedFor+"."),
					advancedOnly:   true,
					extraValues:    map[string]any{"split_dataset": id, "split_build": "hg19"},
				}),
			}
		}
	}
	return []map[string]any{buildAnnotationRow(id, name, buildsMap, version, build, usedFor, downloadSize)}
}

func buildAnnotationRow(id, name string, buildsMap map[string]any, version, build, usedFor, downloadSize string) map[string]any {
	installed := false
	var bytes int64
	extra := map[string]any{}
	for _, b := range []string{"hg38", "hg19"} {
		entry := asMap(buildsMap[b])
		bInstalled := entry != nil && isTruthy(entry["installed"])
		bBytes := int64(0)
		if entry != nil {
			bBytes = sumWithIndex(asString(entry["file"]))
		}
		if bInstalled {
			installed = true
		}
		bytes += bBytes
		if id == "cadd" || id == "gerp" || id == "phylop" {
			if bInstalled {
				extra["status_"+b] = "installed"
				if formatted := FormatDiskBytes(float64(bBytes), false); formatted != "" {
					extra["size_"+b] = formatted
				} else {
					extra["size_"+b] = downloadSize
				}
			} else {
				extra["status_"+b] = "missing"
				extra["size_"+b] = downloadSize
			}
		}
	}
	if id == "gnomad" {
		extra["size_2.1.1"] = "~155 GB"
		extra["size_4.1"] = "~900 GB"
	}
	var tags []map[string]any
	if id == "clinvar" || id == "gnomad" || id == "gerp" || id == "phylop" {
		tags = []map[string]any{makeTag("viewer", "Viewer", "secondary")}
	}
	return buildRefDataRow(refDataRowSpec{
		id:             id,
		name:           name,
		installed:      installed,
		tags:           tags,
		version:        version,
		build:          build,
		usedFor:        usedFor,
		downloadSize:   downloadSize,
		installedBytes: bytes,
		tooltip:        name + " (" + version + ") — " + usedFor + ".",
		advancedOnly:   true,
		extraValues:    extra,
	})
}

func buildGnomadRows(buildsMap map[string]any, releasesMap map[string]any) []map[string]any {
	row := buildAnnotationRow("gnomad", "gnomAD", buildsMap, "v2.1.1 / v4.1", "37 / 38", "Population allele frequencies & IGV track", "~155 GB / ~900 GB")
	values := asMap(row["values"])
	if values == nil {
		values = map[string]any{}
		row["values"] = values
	}
	relInstalled := func(rel string) bool {
		relBuilds := asMap(releasesMap[rel])
		for _, b := range []string{"hg38", "hg19"} {
			if isTruthy(asMap(relBuilds[b])["installed"]) {
				return true
			}
		}
		return false
	}
	r211 := relInstalled("2.1.1")
	r41 := relInstalled("4.1")
	if !r211 && !r41 && row["status"] == "installed" {
		r211 = true
	}
	if r211 {
		values["status_2.1.1"] = "installed"
	} else {
		values["status_2.1.1"] = "missing"
	}
	if r41 {
		values["status_4.1"] = "installed"
	} else {
		values["status_4.1"] = "missing"
	}
	return []map[string]any{row}
}

func confinedRegularFileBytes(root *confined.Reader, relPath string) int64 {
	if root == nil {
		return 0
	}
	var size int64
	if err := dataless.WithoutRecall(func() error {
		// Use confined metadata-only inspection (Lstat) so named pipes/FIFOs never block
		// and cloud dataless files are never opened.
		info, err := root.Lstat(relPath)
		if err == nil && info.Mode().IsRegular() && info.Size() > 0 {
			size = info.Size()
		}
		return nil
	}); err != nil {
		return 0
	}
	return size
}

func confinedCytobandBytes(root *confined.Reader, build string) int64 {
	for _, sub := range []string{"downloads", "ref"} {
		if bytes := confinedRegularFileBytes(root, sub+"/cytobands_"+build+".tsv"); bytes > 0 {
			return bytes
		}
	}
	return 0
}

func findNamedBytes(root *confined.Reader, names []string) int64 {
	var total int64
	for _, name := range names {
		for _, sub := range []string{"downloads", "ref", "microarray", ""} {
			rel := name
			if sub != "" {
				rel = sub + "/" + name
			}
			if b := confinedRegularFileBytes(root, rel); b > 0 {
				total += b
				break
			}
		}
	}
	return total
}

func regularFileBytes(filePath string) int64 {
	if isUnsafeFSPath(filePath) {
		return 0
	}
	var size int64
	if err := dataless.WithoutRecall(func() error {
		info, err := os.Stat(filePath)
		if err == nil && info.Mode().IsRegular() && info.Size() > 0 {
			size = info.Size()
		}
		return nil
	}); err != nil {
		return 0
	}
	return size
}

func sumFilePaths(paths []string) int64 {
	var total int64
	for _, p := range paths {
		total += regularFileBytes(p)
	}
	return total
}

func sumAadrBytes(entry map[string]any) int64 {
	if entry == nil {
		return 0
	}
	switch rawFiles := entry["files"].(type) {
	case []string:
		if len(rawFiles) > 0 {
			return sumFilePaths(rawFiles)
		}
	case []any:
		paths := make([]string, 0, len(rawFiles))
		for _, item := range rawFiles {
			if p := asString(item); p != "" {
				paths = append(paths, p)
			}
		}
		if len(paths) > 0 {
			return sumFilePaths(paths)
		}
	}
	return shallowDirectoryBytes(asString(entry["file"]))
}

func sumWithIndex(filePath string) int64 {
	if filePath == "" {
		return 0
	}
	return regularFileBytes(filePath) + regularFileBytes(filePath+".tbi") + regularFileBytes(filePath+".csi")
}

func shallowDirectoryBytes(dirPath string) int64 {
	if isUnsafeFSPath(dirPath) {
		return 0
	}
	var total int64
	if err := dataless.WithoutRecall(func() error {
		info, err := os.Stat(dirPath)
		if err != nil {
			return nil
		}
		if info.Mode().IsRegular() {
			if info.Size() > 0 {
				total = info.Size()
			}
			return nil
		}
		if !info.IsDir() {
			return nil
		}
		entries, err := os.ReadDir(dirPath)
		if err != nil {
			return nil
		}
		for _, entry := range entries {
			if entry.Type().IsRegular() {
				if fi, err := os.Lstat(filepath.Join(dirPath, entry.Name())); err == nil && fi.Mode().IsRegular() && fi.Size() > 0 {
					total += fi.Size()
				}
			}
		}
		return nil
	}); err != nil {
		return 0
	}
	return total
}

func asFiniteFloat64(v any) (float64, bool) {
	if v == nil {
		return 0, false
	}
	f, ok := tryFloat64(v)
	if !ok || math.IsNaN(f) || math.IsInf(f, 0) {
		return 0, false
	}
	return f, true
}

func packVersion(entry map[string]any, fallback string) string {
	installed, available := asString(entry["installedVersion"]), asString(entry["availableVersion"])
	if isTruthy(entry["updateAvailable"]) && installed != "" && available != "" {
		return installed + " / " + available
	}
	return fallback
}
