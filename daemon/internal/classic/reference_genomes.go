package classic

import (
	"errors"
	"path/filepath"
	"regexp"
	"strings"
)

const advancedAfterGenomeCode = "THGySeqp"

var (
	provT2TCHM13 = Provenance{
		Source:       "https://github.com/marbl/CHM13",
		Organization: "Telomere-to-Telomere (T2T) Consortium / NHGRI",
		License:      "CC0 / Public domain (open research assembly; cite Nurk et al., Science 2022).",
	}
	provT2THPP = Provenance{
		Source:       "https://humanpangenome.org/",
		Organization: "Human Pangenome Reference Consortium (HPRC) & T2T Consortium",
		License:      "CC0 / Open release under HPRC and T2T open data policies; cite HPRC and T2T.",
	}
	provT2THG002 = Provenance{
		Source:       "https://github.com/marbl/HG002",
		Organization: "Telomere-to-Telomere (T2T) Consortium & Genome in a Bottle (NIST)",
		License:      "CC0 / Public domain (openly consented GIAB HG002 sample; cite T2T and GIAB).",
	}
	provGRC1000G = Provenance{
		Source:       "https://www.internationalgenome.org/ (GRC: https://www.ncbi.nlm.nih.gov/grc/human)",
		Organization: "Genome Reference Consortium (GRC) / 1000 Genomes Project (IGSR / NCBI / EMBL-EBI)",
		License:      "Public domain / unrestricted use; acknowledge GRC and the 1000 Genomes Project (IGSR).",
	}
	provUCSCGRC = Provenance{
		Source:       "https://genome.ucsc.edu/",
		Organization: "UCSC Genomics Institute / Genome Reference Consortium (GRC)",
		License:      "Free for any purpose under UCSC download terms (GRC assembly data); credit UCSC and GRC.",
	}
	provEnsemblGRC = Provenance{
		Source:       "https://www.ensembl.org/",
		Organization: "EMBL-EBI / Ensembl & Genome Reference Consortium (GRC)",
		License:      "Open data without restriction under Ensembl's data disclaimer; credit Ensembl and GRC.",
	}
	provGencodeGRC = Provenance{
		Source:       "https://www.gencodegenes.org/",
		Organization: "GENCODE Consortium (EMBL-EBI / Wellcome Sanger Institute)",
		License:      "Open data without restriction; credit GENCODE and GRC.",
	}
	provYSeqRef = Provenance{
		Source:       "https://www.yseq.net/",
		Organization: "YSEQ GmbH (built from public GRC/UCSC/T2T sequences)",
		License:      "Publicly hosted reference assembly derived from GRC/UCSC/T2T public data; check YSEQ for redistribution terms.",
	}
	provSequencingRef = Provenance{
		Source:       "https://sequencing.com/ (based on GRC/1000 Genomes hs38d1)",
		Organization: "Sequencing.com / Genome Reference Consortium (GRC)",
		License:      "Derived from public-domain GRC/NCBI GRCh38 sequences; provided for alignment compatibility.",
	}
	provDogGSD = Provenance{
		Source:       "https://www.ncbi.nlm.nih.gov/datasets/genome/GCF_011100685.1/",
		Organization: "Uppsala University / NCBI RefSeq",
		License:      "Public domain / unrestricted use under NCBI molecular data policies; credit Uppsala University and NCBI.",
	}
	provCatFCA = Provenance{
		Source:       "https://www.ncbi.nlm.nih.gov/datasets/genome/GCF_018350175.1/",
		Organization: "University of Missouri / NCBI RefSeq",
		License:      "Public domain / unrestricted use under NCBI molecular data policies; credit University of Missouri and NCBI.",
	}

	genomeProvenanceByCode = map[string]Provenance{
		"T2Tv20":  provT2TCHM13,
		"T2Tv20u": provT2TCHM13,
		"T2Tv20a": provT2TCHM13,
		"T2Tv11":  provT2TCHM13,
		"T2Tv10":  provT2TCHM13,
		"T2Tv09":  provT2TCHM13,
		"HPPv11":  provT2THPP,
		"HPPv1":   provT2THPP,
		"THGv27":  provT2THG002,
		"THGv20":  provT2THG002,
		"THG1243v3": {
			Source:       "https://ccb.jhu.edu/data/PR1/",
			Organization: "Center for Computational Biology, Johns Hopkins University",
			License:      "Open public/academic release (GenBank/JHU); cite Zimin et al., 2021.",
		},
		"THGySeqp": provYSeqRef,
		"hg37":     provYSeqRef,
		"hs38":     provGRC1000G,
		"hs38a":    provGRC1000G,
		"hs38d1":   provGRC1000G,
		"hs38d1a":  provGRC1000G,
		"hs37":     provGRC1000G,
		"hs37d5":   provGRC1000G,
		"hs37-":    provGRC1000G,
		"hs38DH": {
			Source:       "https://www.internationalgenome.org/",
			Organization: "Genome Reference Consortium (GRC) / 1000 Genomes Project / IPD-IMGT/HLA",
			License:      "GRC/1000G assembly is public domain; included IPD-IMGT/HLA sequences are CC BY-ND (do not mirror or redistribute modified HLA sets without permission).",
		},
		"hs38d1s": provSequencingRef,
		"hs38d1t": provSequencingRef,
		"hs38d1c": {
			Source:       "https://github.com/WGSExtract/wgsextract-cli (based on GRC/NCBI hs38d1 + viral decoys)",
			Organization: "Genome Reference Consortium (GRC) / NCBI",
			License:      "Public domain (GRC/NCBI human reference and GenBank viral decoy sequences).",
		},
		"hs38d1v": {
			Source:       "https://verily.com/ (based on GRC/NCBI hs38d1)",
			Organization: "Verily Life Sciences / Genome Reference Consortium (GRC)",
			License:      "Derived from public-domain GRC/NCBI GRCh38 sequences; provided for alignment compatibility.",
		},
		"hg38": provUCSCGRC,
		"hg19": provUCSCGRC,
		"hg18": provUCSCGRC,
		"hg37w": {
			Source:       "https://github.com/WGSExtract/wgsextract-cli (based on UCSC hg19 + NCBI rCRS)",
			Organization: "WGS Extract / UCSC Genomics Institute / NCBI",
			License:      "Public domain / UCSC & NCBI reference sequence terms; credit GRC, UCSC, and NCBI.",
		},
		"GRCh38":          provEnsemblGRC,
		"GRCh37":          provEnsemblGRC,
		"GRCh38-":         provGencodeGRC,
		"GRCh37-":         provGencodeGRC,
		"Dog_UU_GSD":      provDogGSD,
		"UU_Cfam_GSD_1_0": provDogGSD,
		"Cat_Fca126":      provCatFCA,
	}

	fallbackGenomeTagByCode = map[string]string{
		"hg18":            "hg18h",
		"hg19":            "hg19h",
		"hg37":            "hg37h",
		"hg37w":           "EBI37h",
		"GRCh37-":         "EBI37h",
		"GRCh37":          "EBI37g",
		"hs37-":           "1K37g",
		"hs37":            "1K37g",
		"hs37d5":          "1K37g",
		"hg38":            "hg38h",
		"GRCh38-":         "hg38h",
		"GRCh38":          "EBI38g",
		"hs38":            "1K38h",
		"hs38a":           "1K38h",
		"hs38d1":          "1K38h",
		"hs38d1a":         "1K38h",
		"hs38DH":          "1K38h",
		"hs38d1c":         "1K38ph",
		"hs38d1v":         "1K38ph",
		"hs38d1s":         "1K38pg",
		"hs38d1t":         "1K38pg",
		"T2Tv20":          "T2T CHM13",
		"T2Tv20u":         "T2T CHM13",
		"T2Tv20a":         "T2T CHM13",
		"T2Tv11":          "T2T CHM13",
		"T2Tv10":          "T2T CHM13",
		"T2Tv09":          "T2T CHM13",
		"HPPv11":          "T2T CHM13",
		"HPPv1":           "T2T CHM13",
		"THG1243v3":       "T2T PR1",
		"THGv27":          "T2T HG002",
		"THGv20":          "T2T HG002",
		"THGySeqp":        "T2T HG002",
		"Dog_UU_GSD":      "Dog",
		"UU_Cfam_GSD_1_0": "Dog",
		"Cat_Fca126":      "Cat",
	}

	fallbackGenomeTagRules = []struct {
		tokens []string
		tag    string
	}{
		{tokens: []string{"hg01243", "PR1", "PuertoRican"}, tag: "T2T PR1"},
		{tokens: []string{"HG002", "hg002"}, tag: "T2T HG002"},
		{tokens: []string{"T2T", "CHM13", "chm13"}, tag: "T2T CHM13"},
		{tokens: []string{"Dog", "Canis", "GSD"}, tag: "Dog"},
		{tokens: []string{"Cat", "Felis", "Fca"}, tag: "Cat"},
		{tokens: []string{"GRCh37", "hg19", "hs37", "hg37"}, tag: "GRCh37"},
		{tokens: []string{"GRCh38", "hg38", "hs38"}, tag: "GRCh38"},
		{tokens: []string{"NCBI36", "hg18", "Build 36"}, tag: "NCBI36"},
	}

	reDog     = regexp.MustCompile(`(?i)Dog|Canis|GSD`)
	reCat     = regexp.MustCompile(`(?i)Cat|Felis|Fca`)
	reHG002   = regexp.MustCompile(`(?i)HG002`)
	reCHM13   = regexp.MustCompile(`(?i)CHM13|T2T`)
	reGencode = regexp.MustCompile(`(?i)Gencode`)
	reEnsembl = regexp.MustCompile(`(?i)Ensembl`)
	reUCSC    = regexp.MustCompile(`(?i)UCSC|hg18|hg19|hg38`)
	reSpaces  = regexp.MustCompile(` {2,}`)
)

func genomeProvenance(code, file, label, tag string) Provenance {
	if code != "" {
		if meta, ok := genomeProvenanceByCode[code]; ok {
			return meta
		}
	}
	blob := code + " " + file + " " + label + " " + tag
	switch {
	case reDog.MatchString(blob):
		return provDogGSD
	case reCat.MatchString(blob):
		return provCatFCA
	case reHG002.MatchString(blob):
		return provT2THG002
	case reCHM13.MatchString(blob):
		return provT2TCHM13
	case reGencode.MatchString(blob):
		return provGencodeGRC
	case reEnsembl.MatchString(blob):
		return provEnsemblGRC
	case reUCSC.MatchString(blob):
		return provUCSCGRC
	default:
		return provGRC1000G
	}
}

func genomeLibraryList(doc map[string]any) ([]any, string, error) {
	if doc == nil {
		return nil, "", errors.New("wgsextract ref list printed no genome list.")
	}
	details := asMap(doc["details"])
	if details == nil {
		return nil, "", errors.New("wgsextract ref list printed no genome list.")
	}
	genomes, okG := details["genomes"].([]any)
	genomesDir, okD := details["genomes_dir"].(string)
	if !okG || !okD {
		return nil, "", errors.New("wgsextract ref list printed no genome list.")
	}
	return genomes, genomesDir, nil
}

func genomeModelTag(explicitTag, code, file, description string) string {
	if trimmed := strings.TrimSpace(explicitTag); trimmed != "" {
		return trimmed
	}
	if code != "" {
		if tag, ok := fallbackGenomeTagByCode[code]; ok {
			return tag
		}
	}
	blob := code + " " + file + " " + description
	for _, rule := range fallbackGenomeTagRules {
		for _, tok := range rule.tokens {
			if strings.Contains(blob, tok) {
				return rule.tag
			}
		}
	}
	return file
}

func cleanGenomeLabel(label, source string) string {
	primary := source
	if strings.HasSuffix(source, "-Alt") {
		primary = strings.TrimSuffix(source, "-Alt")
	}
	cleaned := label
	for _, token := range []string{"(Rec)", "(" + source + ")", "(" + primary + ")"} {
		if token != "()" {
			cleaned = strings.ReplaceAll(cleaned, token, "")
		}
	}
	cleaned = strings.ReplaceAll(cleaned, "Canis lupus familiaris", "Canis lupus")
	cleaned = reSpaces.ReplaceAllString(cleaned, " ")
	return strings.TrimSpace(cleaned)
}

// ReferenceGenomesOptions maps `wgsextract --json ref list` to dropdown options
// (installed or unindexed genomes, deduplicated by filename, first selected), matching
// options() in gui/examples/WGSExtract/transforms/reference-genomes.mjs.
func ReferenceGenomesOptions(doc map[string]any) (map[string]any, error) {
	genomes, genomesDir, err := genomeLibraryList(doc)
	if err != nil {
		return nil, err
	}
	seen := make(map[string]struct{}, len(genomes))
	offered := make([]map[string]any, 0, len(genomes))
	for _, item := range genomes {
		genome := asMap(item)
		if genome == nil {
			continue
		}
		file := asString(genome["file"])
		status := asString(genome["status"])
		if _, dup := seen[file]; dup || (status != "installed" && status != "unindexed") {
			continue
		}
		seen[file] = struct{}{}
		opt := map[string]any{
			"id":     filepath.Join(genomesDir, file),
			"title":  asString(genome["label"]),
			"status": status,
		}
		if len(offered) == 0 {
			opt["selected"] = true
		}
		offered = append(offered, opt)
	}
	return map[string]any{"options": offered}, nil
}

// ReferenceGenomesItems maps `wgsextract --json ref list` to Reference Genomes table
// rows and storage facts, matching items() in gui/examples/WGSExtract/transforms/reference-genomes.mjs.
func ReferenceGenomesItems(doc map[string]any) (map[string]any, error) {
	genomes, genomesDir, err := genomeLibraryList(doc)
	if err != nil {
		return nil, err
	}
	advanced := false
	rows := make([]map[string]any, 0, len(genomes))
	for _, item := range genomes {
		genome := asMap(item)
		if genome == nil {
			continue
		}
		code := asString(genome["code"])
		source := asString(genome["source"])
		file := asString(genome["file"])
		label := asString(genome["label"])
		description := asString(genome["description"])
		name := cleanGenomeLabel(label, source)
		tag := genomeModelTag(asString(genome["tag"]), code, file, description)
		prov := genomeProvenance(code, file, label, tag)
		summary := description
		if summary == "" {
			summary = name + " reference genome assembly."
		}
		prov.Summary = summary

		status := asString(genome["status"])
		tags := make([]map[string]any, 0, 5)
		if strings.Contains(label, "(Rec)") {
			tags = append(tags, makeTag("recommended", "Recommended", "primary"))
		}
		if yPar, ok := genome["y_par_masked"].(bool); ok {
			if yPar {
				tags = append(tags, makeTag("y-par-masked", "Y PAR masked", "secondary"))
			} else {
				tags = append(tags, makeTag("y-par-unmasked", "Y PAR unmasked", "warning"))
			}
		}
		if strings.HasSuffix(source, "-Alt") {
			tags = append(tags, makeTag("alt-site", "Alt site", "secondary"))
		}

		var neededNames []string
		for _, n := range asSlice(genome["needed_by"]) {
			if s := strings.TrimSpace(asScalarString(n)); s != "" {
				neededNames = append(neededNames, s)
			}
		}
		neededByStr := strings.Join(neededNames, ", ")
		if len(neededNames) > 0 {
			style := "success"
			if status == "missing" || status == "incomplete" {
				style = "warning"
			}
			tags = append(tags, makeTag("needed", "Needed: "+neededByStr, style))
		}

		var indexNames []string
		for _, idx := range asSlice(genome["indexes"]) {
			if s := strings.TrimSpace(asScalarString(idx)); s != "" {
				indexNames = append(indexNames, s)
			}
		}
		indexesStr := strings.Join(indexNames, " · ")
		if indexesStr == "" && (status == "installed" || status == "unindexed") {
			indexesStr = "None"
		}

		sn := ""
		if genome["sn_count"] != nil {
			sn = asScalarString(genome["sn_count"])
		}
		sizeStr := asString(genome["size"])
		if sizeStr == "" {
			if rb := asFloat64(genome["remote_bytes"]); rb > 0 {
				sizeStr = FormatDiskBytes(rb, false)
			}
		}

		row := map[string]any{
			"id":      code + "-" + source + "-" + file,
			"title":   name,
			"status":  status,
			"tags":    tags,
			"tooltip": FormatProvenanceTooltip(prov),
			"values": map[string]any{
				"name":        name,
				"indexes":     indexesStr,
				"size":        sizeStr,
				"needed_by":   neededByStr,
				"tag":         tag,
				"source":      source,
				"code":        code,
				"final":       file,
				"ref":         filepath.Join(genomesDir, file),
				"description": description,
				"sn":          sn,
			},
		}
		if advanced {
			row["advancedOnly"] = true
		}
		if code == advancedAfterGenomeCode {
			advanced = true
		}
		rows = append(rows, row)
	}

	storageBytes := RecursiveDirectoryBytes(genomesDir, nil)
	facts := []map[string]any{
		{"label": "Storage used", "value": FormatDiskBytes(float64(storageBytes), true)},
	}
	return map[string]any{"items": rows, "facts": facts}, nil
}
