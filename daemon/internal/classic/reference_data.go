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
	"bootstrap": {
		Summary:      "Core reference support files: liftover chains, microarray chip templates, and N-count tables.",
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
		Source:       "https://github.com/WGSExtract/wgsextract-cli/releases/tag/dbsnp-157-common-1",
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
	row := map[string]any{
		"id":      spec.id,
		"title":   spec.name,
		"status":  status,
		"tags":    tags,
		"tooltip": referenceDataTooltip(spec.id, spec.tooltip),
		"values": map[string]any{
			"name":    spec.name,
			"version": spec.version,
			"build":   spec.build,
			"usedFor": spec.usedFor,
			"size":    sizeVal,
		},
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

	cytoHG38Bytes := confinedCytobandBytes(confinedRef, "hg38")
	cytoHG19Bytes := confinedCytobandBytes(confinedRef, "hg19")

	vepVersionStr := "v116"
	if len(vepVersions) > 0 {
		vepVersionStr = strings.Join(vepVersions, ", ")
	}

	rows := []map[string]any{
		buildRefDataRow(refDataRowSpec{
			id:              "bootstrap",
			name:            "Library Bootstrap",
			installed:       bootstrapInstalled,
			updateAvailable: bootstrap["updateAvailable"] == true,
			tags:            []map[string]any{makeTag("required", "Required", "primary")},
			version:         bootstrapVersion,
			build:           "All",
			usedFor:         "Liftover chains, chip templates, N-counts",
			downloadSize:    bootstrapSize,
			tooltip:         "Core reference support files: liftover chains, microarray chip templates, and N-count tables.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:             "gene-map",
			name:           "Gene Map",
			installed:      isTruthy(asMap(details["geneMap"])["installed"]),
			tags:           []map[string]any{makeTag("viewer", "Viewer", "secondary")},
			version:        "RefSeq",
			build:          "37 / 38",
			usedFor:        "Gene filtering & IGV gene spans/search",
			downloadSize:   "~2 MB",
			installedBytes: findNamedBytes(confinedRef, []string{"genes_hg19.tsv", "genes_hg38.tsv"}),
			tooltip:        "Lightweight RefSeq gene-to-coordinate maps (GRCh37 and GRCh38) used by VCF/BAM gene filters and the Genome Viewer.",
		}),
		dbsnpRow(asMap(dbsnp["hg38"]), "hg38", "GRCh38", "38", "~44M", "~460 MB"),
		dbsnpRow(asMap(dbsnp["hg19"]), "hg19", "GRCh37", "37", "~43M", "~450 MB"),
		dbsnpRow(asMap(dbsnp["t2t"]), "t2t", "T2T-CHM13", "T2T", "~42M", "~430 MB"),
		buildRefDataRow(refDataRowSpec{
			id:             "cytobands-hg38",
			name:           "Cytobands (GRCh38)",
			installed:      cytoHG38Bytes > 0,
			tags:           []map[string]any{makeTag("viewer", "Viewer", "secondary")},
			version:        "UCSC",
			build:          "38",
			usedFor:        "IGV chromosome ideogram (GRCh38)",
			downloadSize:   "~40 KB",
			installedBytes: cytoHG38Bytes,
			tooltip:        "UCSC GRCh38 chromosome banding table for the Genome Viewer ideogram.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:             "cytobands-hg19",
			name:           "Cytobands (GRCh37)",
			installed:      cytoHG19Bytes > 0,
			tags:           []map[string]any{makeTag("viewer", "Viewer", "secondary")},
			version:        "UCSC",
			build:          "37",
			usedFor:        "IGV chromosome ideogram (GRCh37)",
			downloadSize:   "~40 KB",
			installedBytes: cytoHG19Bytes,
			tooltip:        "UCSC GRCh37 chromosome banding table for the Genome Viewer ideogram.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:           "annotation-vcf",
			name:         "Annotation VCFs (Microarray)",
			installed:    isTruthy(asMap(details["annotationVcf"])["installed"]),
			version:      "Chip targets",
			build:        "37 / 38",
			usedFor:      "Microarray export & general VCF annotation",
			downloadSize: "~25 MB (built)",
			installedBytes: findNamedBytes(confinedRef, []string{
				"All_SNPs_hg19_ref.tab.gz", "All_SNPs_hg19_ref.tab.gz.tbi",
				"All_SNPs_hg38_ref.tab.gz", "All_SNPs_hg38_ref.tab.gz.tbi",
			}),
			tooltip: "Genome-wide GRCh37 and GRCh38 SNP target files built from the bootstrap chip templates.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:             "aadr-2m",
			name:           "AADR SNP Panels (HO, 1240K, 2M)",
			installed:      isTruthy(asMap(details["aadr"])["installed"]),
			version:        "v66.p1 (HO, 1240K, 2M)",
			build:          "37 / 38 / T2T",
			usedFor:        "Ancient DNA / AADR microarray export",
			downloadSize:   "~38 MB",
			installedBytes: sumAadrBytes(asMap(details["aadr"])),
			tooltip:        "Hash-pinned CC0 AADR v66.p1 SNP marker panels (HO, 1240K, and 2M).",
		}),
		buildRefDataRow(refDataRowSpec{
			id:             "ancestry-reference",
			name:           "Ancestral Roots Reference (HGDP + 1KG)",
			installed:      isTruthy(asMap(details["ancestry"])["installed"]),
			version:        "v1 (K=7, K=12)",
			build:          "37 / 38 / T2T",
			usedFor:        "Ancestral Roots & polygenic score percentiles",
			downloadSize:   "~16 MB",
			installedBytes: sumFilePaths([]string{asString(asMap(details["ancestry"])["file"])}),
			tooltip:        "Hash-pinned HGDP + 1000 Genomes reference that Ancestral Roots, an admixture calculator (ancestry admixture), needs.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:             "ybrowse",
			name:           "yBrowse Y-SNPs",
			installed:      isTruthy(asMap(details["ybrowse"])["installed"]),
			version:        "GRCh38 snapshot",
			build:          "38",
			usedFor:        "Y-chromosome SNP names & extraction",
			downloadSize:   "~25 MB",
			installedBytes: shallowDirectoryBytes(asString(asMap(details["ybrowse"])["file"])),
			tooltip:        "Verified sites-only GRCh38 yBrowse Y-SNP reference snapshot.",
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
			id:             "spliceai",
			name:           "SpliceAI Scores",
			installed:      isTruthy(asMap(details["spliceai"])["installed"]),
			version:        "v1.4 MANE",
			build:          "38",
			usedFor:        "Splicing impact annotation",
			downloadSize:   "~1.4 GB",
			installedBytes: sumWithIndex(asString(asMap(details["spliceai"])["file"])),
			tooltip:        "Precomputed SpliceAI scores for GRCh38 MANE Select SNVs (academic/non-profit terms).",
		}),
		buildRefDataRow(refDataRowSpec{
			id:             "alphamissense",
			name:           "AlphaMissense Scores",
			installed:      isTruthy(asMap(details["alphamissense"])["installed"]),
			version:        "v1",
			build:          "37 / 38",
			usedFor:        "Missense pathogenicity scores",
			downloadSize:   "~1.2 GB",
			installedBytes: sumWithIndex(asString(asMap(details["alphamissense"])["file"])),
			tooltip:        "AlphaMissense missense variant pathogenicity scores for GRCh37 and GRCh38.",
		}),
		buildRefDataRow(refDataRowSpec{
			id:             "pharmgkb",
			name:           "PharmGKB Annotations",
			installed:      isTruthy(asMap(details["pharmgkb"])["installed"]),
			version:        "Latest",
			build:          "38",
			usedFor:        "Pharmacogenomic variant annotation",
			downloadSize:   "~15 MB",
			installedBytes: sumWithIndex(asString(asMap(details["pharmgkb"])["file"])),
			tooltip:        "PharmGKB clinical pharmacogenomic annotations.",
		}),
		// Advanced annotation resources
		buildAnnotationRow("clinvar", "ClinVar", asMap(annotations["clinvar"]), "Latest (NCBI)", "37 / 38", "Clinical significance & IGV track", "~200 MB"),
		buildAnnotationRow("revel", "REVEL", asMap(annotations["revel"]), "v1.3", "37 / 38", "Missense pathogenicity scores", "~2.5 GB"),
		buildAnnotationRow("gnomad", "gnomAD", asMap(annotations["gnomad"]), "v2.1.1 / v4.1", "37 / 38", "Population allele frequencies & IGV track", "~10 GB (v2.1.1)"),
		buildAnnotationRow("cadd", "CADD", asMap(annotations["cadd"]), "v1.7", "37 / 38", "Whole-genome deleteriousness scores", "~85 GB / build"),
		buildAnnotationRow("gerp", "GERP++", asMap(annotations["gerp"]), "RS (bigWig)", "37 / 38", "Evolutionary conservation & IGV track", "~10 GB / build"),
		buildAnnotationRow("phylop", "PhyloP", asMap(annotations["phylop"]), "100-way (bigWig)", "37 / 38", "Evolutionary conservation & IGV track", "~10 GB / build"),
	}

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

func buildAnnotationRow(id, name string, buildsMap map[string]any, version, build, usedFor, downloadSize string) map[string]any {
	installed := false
	var bytes int64
	for _, rawEntry := range buildsMap {
		entry := asMap(rawEntry)
		if entry == nil {
			continue
		}
		if isTruthy(entry["installed"]) {
			installed = true
		}
		bytes += sumWithIndex(asString(entry["file"]))
	}
	return buildRefDataRow(refDataRowSpec{
		id:             id,
		name:           name,
		installed:      installed,
		version:        version,
		build:          build,
		usedFor:        usedFor,
		downloadSize:   downloadSize,
		installedBytes: bytes,
		tooltip:        name + " (" + version + ") — " + usedFor + ".",
		advancedOnly:   true,
	})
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
