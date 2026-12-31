package classic

import (
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
)

const myGenomesSingletsID = "Microarray Singlets"

type roleLabelEntry struct {
	role  string
	label string
}

var roleLabelOrder = []roleLabelEntry{
	{role: "fastq", label: "FASTQ"},
	{role: "alignment", label: "BAM/CRAM"},
	{role: "vcf", label: "VCF"},
	{role: "microarray", label: "RAW"},
	{role: "fasta", label: "FASTA"},
	{role: "other", label: ""},
}

var roleLabelMap = map[string]string{
	"fastq":      "FASTQ",
	"alignment":  "BAM/CRAM",
	"vcf":        "VCF",
	"microarray": "RAW",
	"fasta":      "FASTA",
	"other":      "",
}

// MajorBuildInfo holds the short major build label and full display name.
type MajorBuildInfo struct {
	Label string `json:"label"`
	Name  string `json:"name"`
}

type majorBuildRule struct {
	label string
	name  string
	re    *regexp.Regexp
}

var (
	majorBuildRules = []majorBuildRule{
		{label: "T3", name: "T2T-PR1", re: regexp.MustCompile(`^(?:t2t[ -]?)?pr1$|^thg1243v3$|^hg01243v3$`)},
		{label: "T2", name: "T2T-HG002", re: regexp.MustCompile(`^(?:t2t[ -]?)?hg002|^thgv\d+|^thgyseqp$`)},
		{label: "T1", name: "T2T-CHM13 (aka T2T-HS1)", re: regexp.MustCompile(`^t2t|^chm13|^hs1$|^hppv\d+`)},
		{label: "36", name: "NCBI36", re: regexp.MustCompile(`^36$|^ncbi36|^hg18|^b36$|^build\s*36$`)},
		{label: "37", name: "GRCh37", re: regexp.MustCompile(`^37$|^grch37|^hg19|^hg37|^hs37`)},
		{label: "38", name: "GRCh38", re: regexp.MustCompile(`^38$|^grch38|^hg38|^hs38`)},
	}
	reportExtRe = regexp.MustCompile(`\.(?:txt|csv|tsv|jpe?g|png|gif|svg|html?|pdf|zip)$`)
	cramExtRe   = regexp.MustCompile(`\.cram(?:\.|$)`)
	samExtRe    = regexp.MustCompile(`\.sam(?:\.|$)`)
	fileSplitRe = regexp.MustCompile(`[\\/]`)
)

// FormatSize formats a decimal byte count as humans read it (e.g. "0 B", "1.5 KB", "1.5 GB"),
// matching formatSize in gui/examples/WGSExtract/transforms/mygenomes.mjs.
func FormatSize(bytes float64) string {
	value := bytes
	if math.IsNaN(value) || math.IsInf(value, 0) {
		value = 0
	}
	for _, unit := range []string{"B", "KB", "MB", "GB"} {
		if value < 1000 {
			if unit == "B" {
				return formatFixed(value, 0) + " " + unit
			}
			return formatFixed(value, 1) + " " + unit
		}
		value /= 1000
	}
	return formatFixed(value, 1) + " TB"
}

// MajorBuild maps a reference build name to its major build label and full name,
// matching majorBuild in gui/examples/WGSExtract/transforms/mygenomes.mjs.
func MajorBuild(build string) MajorBuildInfo {
	value := strings.TrimSpace(build)
	lower := strings.ToLower(value)
	for _, rule := range majorBuildRules {
		if rule.re.MatchString(lower) {
			return MajorBuildInfo{Label: rule.label, Name: rule.name}
		}
	}
	return MajorBuildInfo{Label: value, Name: ""}
}

func myGenomesFileTypes(roles map[string]any) string {
	if len(roles) == 0 {
		return ""
	}
	parts := make([]string, 0, len(roleLabelOrder))
	for _, entry := range roleLabelOrder {
		if entry.label != "" && isTruthy(roles[entry.role]) {
			parts = append(parts, entry.label)
		}
	}
	return strings.Join(parts, " · ")
}

func formatDepth(value any, sequencingType string, wesDepth any) string {
	if sequencingType == "WES" && wesDepth != nil && asScalarString(wesDepth) != "" {
		return asScalarString(wesDepth) + "x WES"
	}
	if value == nil || asScalarString(value) == "" {
		return ""
	}
	return asScalarString(value) + "x"
}

func myGenomesDetails(doc map[string]any, command string) (map[string]any, error) {
	if doc != nil {
		if d := asMap(doc["details"]); d != nil {
			return d, nil
		}
		if errMap := asMap(doc["error"]); errMap != nil {
			if msg := asString(errMap["message"]); msg != "" {
				return nil, fmt.Errorf("%s", msg)
			}
		}
	}
	return nil, fmt.Errorf("wgsextract library %s printed no details.", command)
}

func myGenomesFileName(p string) string {
	parts := fileSplitRe.Split(p, -1)
	if len(parts) == 0 {
		return ""
	}
	return parts[len(parts)-1]
}

func myGenomesFileFolder(p string) string {
	name := myGenomesFileName(p)
	cut := len(p) - len(name) - 1
	if cut <= 0 {
		return ""
	}
	return p[:cut]
}

var subtypeKindLabels = map[string]string{
	"vcf_snp":              "SNP VCF",
	"vcf_indel":            "InDel VCF",
	"vcf_cnv":              "CNV VCF",
	"vcf_sv":               "SV VCF",
	"vcf_gvcf":             "gVCF",
	"vcf_chry":             "chrY VCF",
	"vcf_chrm":             "chrM VCF",
	"vcf_chry_annotated":   "chrY Ann. VCF",
	"fasta_mtdna":          "mtDNA FASTA",
	"fasta_cfasta":         "cFASTA",
	"fasta_hfasta":         "hFASTA",
	"microarray_generated": "Generated RAW",
}

var primarySlotLabels = map[string]string{
	"alignment":          "Default",
	"alignment_chry":     "Default chrY",
	"alignment_chrm":     "Default chrM",
	"vcf":                "Default",
	"vcf_snp":            "Default SNP",
	"vcf_indel":          "Default InDel",
	"vcf_cnv":            "Default CNV",
	"vcf_sv":             "Default SV",
	"vcf_chry":           "Default chrY",
	"vcf_chrm":           "Default chrM",
	"vcf_chry_annotated": "Default chrY ann.",
	"fasta_mtdna":        "Default mtDNA",
	"fasta_cfasta":       "Default cFASTA",
	"microarray":         "Default RAW",
	"fastq_r1":           "Default",
	"fastq_r2":           "Default",
}

func myGenomesFileKind(file map[string]any) string {
	role := asString(file["role"])
	subtype := asString(file["subtype"])
	p := asString(file["path"])
	if label, ok := subtypeKindLabels[subtype]; ok {
		return label
	}
	if role == "other" {
		if isTruthy(file["online_only"]) {
			return ""
		}
		if reportExtRe.MatchString(strings.ToLower(myGenomesFileName(p))) {
			return "Report"
		}
		return ""
	}
	if role != "alignment" {
		return roleLabelMap[role]
	}
	name := strings.ToLower(myGenomesFileName(p))
	base := "BAM"
	switch {
	case cramExtRe.MatchString(name):
		base = "CRAM"
	case samExtRe.MatchString(name):
		base = "SAM"
	}
	switch subtype {
	case "alignment_chry":
		return "chrY " + base
	case "alignment_chrm":
		return "chrM " + base
	default:
		return base
	}
}

func makeTag(id, title, style string) map[string]any {
	if style == "" {
		style = "secondary"
	}
	return map[string]any{"id": id, "title": title, "style": style}
}

// MyGenomesEntries maps `wgsextract --json library list` to rows for the My Genomes table,
// matching entries() in gui/examples/WGSExtract/transforms/mygenomes.mjs.
func MyGenomesEntries(doc map[string]any) (map[string]any, error) {
	library, err := myGenomesDetails(doc, "list")
	if err != nil {
		return nil, err
	}
	rawEntries := asSlice(library["entries"])
	rows := make([]map[string]any, 0, len(rawEntries)+1)
	for _, item := range rawEntries {
		entry := asMap(item)
		if entry == nil {
			continue
		}
		roles := asMap(entry["roles"])
		primary := asMap(entry["primary"])
		id := asScalarString(entry["id"])
		name := asString(entry["name"])
		title := name
		if title == "" {
			title = id
		}
		buildInfo := MajorBuild(asScalarString(entry["build"]))
		tags := []map[string]any{}
		if isTruthy(entry["missing"]) {
			tags = append(tags, makeTag("missing", "Missing files", "warning"))
		}
		row := map[string]any{
			"id":    id,
			"title": title,
			"tags":  tags,
			"values": map[string]any{
				"kind":             "genome",
				"sample_id":        asScalarString(entry["sample_id"]),
				"sex":              asScalarString(entry["sex"]),
				"first_tested":     asScalarString(entry["first_tested"]),
				"build":            buildInfo.Label,
				"build_name":       buildInfo.Name,
				"depth":            formatDepth(entry["depth"], asString(entry["sequencing_type"]), entry["wes_depth"]),
				"files":            scalarOrDefault(entry["files"], "0"),
				"size":             FormatSize(asFloat64(entry["size"])),
				"file_types":       myGenomesFileTypes(roles),
				"outputs":          scalarOrDefault(entry["outputs"], "0"),
				"folder":           asScalarString(entry["folder"]),
				"bam_path":         asScalarString(primary["alignment"]),
				"vcf_path":         asScalarString(primary["vcf"]),
				"fastq_r1":         asScalarString(primary["fastq_r1"]),
				"fastq_r2":         asScalarString(primary["fastq_r2"]),
				"chip_file":        asScalarString(entry["microarray"]),
				"cfasta_info_file": asScalarString(primary["fasta_cfasta"]),
			},
		}
		if folder, ok := entry["folder"]; ok && folder != nil {
			row["tooltip"] = asScalarString(folder)
		}
		rows = append(rows, row)
	}

	if singlets := asMap(library["singlets"]); singlets != nil && isTruthy(singlets["testers"]) {
		sid := asString(singlets["id"])
		if sid == "" {
			sid = myGenomesSingletsID
		}
		rows = append(rows, map[string]any{
			"id":    sid,
			"title": sid,
			"tags":  []map[string]any{makeTag("singlets", "Microarray singlets", "secondary")},
			"values": map[string]any{
				"kind":       "singlets",
				"testers":    asScalarString(singlets["testers"]),
				"files":      scalarOrDefault(singlets["files"], "0"),
				"size":       FormatSize(asFloat64(singlets["size"])),
				"file_types": myGenomesFileTypes(map[string]any{"microarray": true}),
			},
		})
	}

	return map[string]any{"rows": rows}, nil
}

// MyGenomesFiles maps `wgsextract --json library show` to rows and facts,
// matching files() in gui/examples/WGSExtract/transforms/mygenomes.mjs.
func MyGenomesFiles(doc map[string]any) (map[string]any, error) {
	shown, err := myGenomesDetails(doc, "show")
	if err != nil {
		return nil, err
	}
	primarySlotsByPath := make(map[string][]string)
	for slot, v := range asMap(shown["primary"]) {
		p := asScalarString(v)
		if p != "" {
			primarySlotsByPath[p] = append(primarySlotsByPath[p], slot)
		}
	}
	rawFiles := asSlice(shown["file_list"])
	rows := make([]map[string]any, 0, len(rawFiles))
	shownID := asScalarString(shown["id"])

	for _, item := range rawFiles {
		file := asMap(item)
		if file == nil {
			continue
		}
		filePath := asScalarString(file["path"])
		tags := make([]map[string]any, 0, 5)
		if asString(file["origin"]) == "lab" {
			tags = append(tags, makeTag("lab", "Lab original", "success"))
		} else {
			tags = append(tags, makeTag("generated", "Generated", "secondary"))
		}
		if slots := primarySlotsByPath[filePath]; len(slots) > 0 {
			label := "Default"
			for _, s := range slots {
				if l, ok := primarySlotLabels[s]; ok && l != "Default" {
					label = l
					break
				}
			}
			tags = append(tags, makeTag("default", label, "primary"))
		}
		if isTruthy(file["online_only"]) {
			tags = append(tags, makeTag("online_only", "Online only", "warning"))
		}
		if exists, ok := file["exists"].(bool); ok && !exists {
			tags = append(tags, makeTag("missing", "Missing", "warning"))
		}
		if isTruthy(file["archive"]) {
			tags = append(tags, makeTag("zipped", "Zipped", "secondary"))
		}

		stats := asMap(file["stats"])
		buildInfo := MajorBuild(asScalarString(stats["build"]))
		readsStr := ""
		if isTruthy(stats["reads_m"]) {
			readsStr = asScalarString(stats["reads_m"]) + " M"
		}
		entryVal := asScalarString(file["entry"])
		if entryVal == "" {
			entryVal = shownID
		}

		rows = append(rows, map[string]any{
			"id":      filePath,
			"title":   myGenomesFileName(filePath),
			"tooltip": filePath,
			"tags":    tags,
			"values": map[string]any{
				"path":       filePath,
				"role":       asScalarString(file["role"]),
				"kind":       myGenomesFileKind(file),
				"tester":     asScalarString(file["tester"]),
				"entry":      entryVal,
				"build":      buildInfo.Label,
				"build_name": buildInfo.Name,
				"depth":      formatDepth(stats["depth"], asString(stats["sequencing_type"]), stats["wes_depth"]),
				"reads":      readsStr,
				"vendor":     asScalarString(stats["vendor"]),
				"size":       FormatSize(asFloat64(file["size"])),
				"folder":     myGenomesFileFolder(filePath),
			},
		})
	}

	return map[string]any{
		"rows":  rows,
		"facts": myGenomesEntryFacts(shown),
	}, nil
}

func myGenomesBuildFact(build string) string {
	info := MajorBuild(build)
	if info.Name != "" {
		return info.Label + ": " + info.Name
	}
	return info.Label
}

func myGenomesEntryFacts(shown map[string]any) []map[string]any {
	type pair struct {
		label string
		value string
	}
	var pairs []pair
	if asString(shown["kind"]) == "singlets" {
		pairs = []pair{
			{"Entry", asScalarString(shown["id"])},
			{"Testers", strconv.Itoa(len(asSlice(shown["testers"])))},
		}
	} else {
		filesCount := scalarOrDefault(shown["files"], "0")
		pairs = []pair{
			{"Entry", asScalarString(shown["name"])},
			{"Sample ID", asScalarString(shown["sample_id"])},
			{"Sex", asScalarString(shown["sex"])},
			{"Build", myGenomesBuildFact(asScalarString(shown["build"]))},
			{"Files", filesCount + ", " + FormatSize(asFloat64(shown["size"]))},
			{"Folder", asScalarString(shown["folder"])},
		}
	}
	facts := make([]map[string]any, 0, len(pairs))
	for _, p := range pairs {
		if p.value != "" {
			facts = append(facts, map[string]any{"label": p.label, "value": p.value})
		}
	}
	return facts
}

// MyGenomesProposals maps `wgsextract --json library scan` to proposal rows,
// matching proposals() in gui/examples/WGSExtract/transforms/mygenomes.mjs.
func MyGenomesProposals(doc map[string]any) (map[string]any, error) {
	plan, err := myGenomesDetails(doc, "scan")
	if err != nil {
		return nil, err
	}
	rawEntries := asSlice(plan["entries"])
	rawSinglets := asSlice(plan["singlets"])
	proposed := make([]any, 0, len(rawEntries)+len(rawSinglets))
	proposed = append(proposed, rawEntries...)
	proposed = append(proposed, rawSinglets...)

	rows := make([]map[string]any, 0, len(proposed))
	for _, rawItem := range proposed {
		item := asMap(rawItem)
		if item == nil {
			continue
		}
		filesList := asSlice(item["files"])
		seenKinds := make(map[string]struct{})
		kinds := make([]string, 0, len(filesList))
		var totalSize float64
		labCount := 0
		for _, rf := range filesList {
			f := asMap(rf)
			if f == nil {
				continue
			}
			if label := roleLabelMap[asString(f["role"])]; label != "" {
				if _, ok := seenKinds[label]; !ok {
					seenKinds[label] = struct{}{}
					kinds = append(kinds, label)
				}
			}
			totalSize += asFloat64(f["size"])
			if asString(f["origin"]) != "generated" {
				labCount++
			}
		}
		genCount := len(filesList) - labCount
		var filesSummary string
		switch {
		case labCount > 0 && genCount > 0:
			filesSummary = fmt.Sprintf("%d (%d lab, %d gen)", len(filesList), labCount, genCount)
		case genCount > 0:
			filesSummary = fmt.Sprintf("%d (gen)", len(filesList))
		default:
			filesSummary = strconv.Itoa(len(filesList))
		}

		otherNames := make([]string, 0)
		for _, on := range asSlice(item["other_names"]) {
			otherNames = append(otherNames, asScalarString(on))
		}

		tags := make([]map[string]any, 0, 2)
		if asString(item["kind"]) == "microarray" {
			tags = append(tags, makeTag("singlet", "Microarray singlet", "secondary"))
		} else {
			tags = append(tags, makeTag("genome", "Genome", "secondary"))
		}
		if isTruthy(item["existing"]) {
			tags = append(tags, makeTag("existing", "Adds to an entry", "primary"))
		}

		rows = append(rows, map[string]any{
			"id":      asScalarString(item["key"]),
			"title":   asScalarString(item["name"]),
			"tooltip": strings.Join(otherNames, ", "),
			"tags":    tags,
			"values": map[string]any{
				"key":       asScalarString(item["key"]),
				"adds_to":   asScalarString(item["existing"]),
				"sample_id": asScalarString(item["sample_id"]),
				"files":     filesSummary,
				"kinds":     strings.Join(kinds, ", "),
				"size":      FormatSize(totalSize),
				"folder":    asScalarString(item["folder"]),
			},
		})
	}

	return map[string]any{"rows": rows}, nil
}
