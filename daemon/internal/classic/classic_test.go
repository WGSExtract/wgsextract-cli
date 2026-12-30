package classic

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"testing"
)

func mustDecodeObj(t *testing.T, raw string) map[string]any {
	t.Helper()
	val, err := decodeBoundedJSON([]byte(raw))
	if err != nil {
		t.Fatalf("decode json: %v", err)
	}
	m, ok := val.(map[string]any)
	if !ok {
		t.Fatalf("expected object, got %T", val)
	}
	return m
}

func TestTooltipFormat(t *testing.T) {
	got := FormatProvenanceTooltip(Provenance{
		Summary:      "Reads alignments.",
		Source:       "https://example.org",
		Organization: "Example Org",
		License:      "MIT",
	}, ExtraField{Label: "Installed path", Value: "/usr/bin/tool"}, ExtraField{Label: "Empty", Value: ""})

	want := strings.Join([]string{
		"Reads alignments.",
		"Source: https://example.org",
		"Organization: Example Org",
		"License: MIT",
		"Installed path: /usr/bin/tool",
	}, "\n")
	if got != want {
		t.Fatalf("tooltip mismatch:\ngot:  %q\nwant: %q", got, want)
	}
}

func TestCoverageStatusValues(t *testing.T) {
	cases := []struct {
		raw  string
		want string
	}{
		{`{"details":{"current":true}}`, "true"},
		{`{"details":{"current":false}}`, "false"},
		{`{"details":{"current":"true"}}`, "false"},
		{`{"details":{}}`, "false"},
		{`{}`, "false"},
	}
	for _, tc := range cases {
		res, err := ApplyTransform("coverage", "transforms/coverage-status.mjs", "values", []byte(tc.raw))
		if err != nil {
			t.Fatalf("ApplyTransform(%s): %v", tc.raw, err)
		}
		vals := res["values"].(map[string]any)
		if vals["coverage_done"] != tc.want {
			t.Fatalf("input %s: got %q, want %q", tc.raw, vals["coverage_done"], tc.want)
		}
	}
}

func TestFormatSizeAndDiskBytes(t *testing.T) {
	in := []float64{0, 999, 1500, 640_000_000, 1_500_000_000, 2e12}
	want := []string{"0 B", "999 B", "1.5 KB", "640.0 MB", "1.5 GB", "2.0 TB"}
	for i, b := range in {
		if got := FormatSize(b); got != want[i] {
			t.Fatalf("FormatSize(%v) = %q, want %q", b, got, want[i])
		}
	}

	if got := FormatDiskBytes(0, false); got != "" {
		t.Fatalf("FormatDiskBytes(0, false) = %q, want empty", got)
	}
	if got := FormatDiskBytes(0, true); got != "0 B" {
		t.Fatalf("FormatDiskBytes(0, true) = %q, want 0 B", got)
	}
	if got := FormatDiskBytes(-1, true); got != "" {
		t.Fatalf("FormatDiskBytes(-1, true) = %q, want empty", got)
	}
	if got := FormatDiskBytes(5120, false); got != "5.0 KB" {
		t.Fatalf("FormatDiskBytes(5120) = %q, want 5.0 KB", got)
	}
	if got := FormatDiskBytes(2.5*1024*1024*1024, false); got != "2.5 GB" {
		t.Fatalf("FormatDiskBytes(2.5 GiB) = %q, want 2.5 GB", got)
	}
	if got := FormatDiskBytes(1.25*1024*1024*1024*1024, false); got != "1.25 TB" {
		t.Fatalf("FormatDiskBytes(1.25 TiB) = %q, want 1.25 TB", got)
	}

	// Boundary-value parity with ECMA-262 Number.prototype.toFixed (verified against Node.js).
	boundary := []struct {
		bytes float64
		want  string
	}{
		{1149, "1.1 KB"},
		{1150, "1.1 KB"}, // 1150/1000 is 1.14999999999999991118... in IEEE-754 -> Node toFixed(1) = "1.1"
		{1151, "1.2 KB"},
		{1250, "1.3 KB"},
		{1350, "1.4 KB"},
		{1450, "1.4 KB"},
		{1500, "1.5 KB"},
		{1550, "1.6 KB"},
		{1005, "1.0 KB"},
		{2550, "2.5 KB"},
		{35855, "35.9 KB"},
		{1_150_000, "1.1 MB"},
	}
	for _, tc := range boundary {
		if got := FormatSize(tc.bytes); got != tc.want {
			t.Fatalf("FormatSize(%v) = %q, want %q (Node toFixed parity)", tc.bytes, got, tc.want)
		}
	}
}

func TestRecursiveDirectoryBytesBoundedEntryBudget(t *testing.T) {
	dir := t.TempDir()
	for i := 0; i < 40; i++ {
		name := filepath.Join(dir, "f"+string(rune('a'+i/26))+string(rune('a'+i%26))+".bin")
		if err := os.WriteFile(name, make([]byte, 100), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	got := RecursiveDirectoryBytes(dir, &DiskUsageOptions{MaxEntries: 10})
	if got != 1000 {
		t.Fatalf("RecursiveDirectoryBytes with MaxEntries=10 = %d, want 1000", got)
	}
}

func TestRecursiveDirectoryBytesHardlinksAndSymlinks(t *testing.T) {
	dir := t.TempDir()
	sub := filepath.Join(dir, "sub")
	excl := filepath.Join(dir, "excluded")
	outside := t.TempDir()
	if err := os.MkdirAll(sub, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(excl, 0o755); err != nil {
		t.Fatal(err)
	}

	f1 := filepath.Join(dir, "a.bin")
	if err := os.WriteFile(f1, bytes.Repeat([]byte("a"), 4096), 0o644); err != nil {
		t.Fatal(err)
	}
	// Excluded file must not be counted.
	if err := os.WriteFile(filepath.Join(excl, "skip.bin"), bytes.Repeat([]byte("s"), 8192), 0o644); err != nil {
		t.Fatal(err)
	}
	// External file pointed to by descendant symlink must not be counted (prevents cycles/escapes).
	extFile := filepath.Join(outside, "ext.bin")
	if err := os.WriteFile(extFile, bytes.Repeat([]byte("e"), 16384), 0o644); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS != "windows" {
		if err := os.Symlink(extFile, filepath.Join(sub, "escape.bin")); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(dir, filepath.Join(sub, "loop")); err != nil {
			t.Fatal(err)
		}
		// Hardlink must be deduplicated on Unix.
		if err := os.Link(f1, filepath.Join(sub, "hardlink.bin")); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(sub, "b.bin"), bytes.Repeat([]byte("b"), 1024), 0o644); err != nil {
		t.Fatal(err)
	}

	got := RecursiveDirectoryBytes(dir, &DiskUsageOptions{ExcludePaths: []string{excl}})
	want := int64(5120)
	if got != want {
		t.Fatalf("RecursiveDirectoryBytes = %d, want %d", got, want)
	}

	// Symlinked root itself IS followed.
	if runtime.GOOS != "windows" {
		linkRoot := filepath.Join(outside, "root-link")
		if err := os.Symlink(dir, linkRoot); err != nil {
			t.Fatal(err)
		}
		if gotLink := RecursiveDirectoryBytes(linkRoot, &DiskUsageOptions{ExcludePaths: []string{excl}}); gotLink != want {
			t.Fatalf("symlinked root RecursiveDirectoryBytes = %d, want %d", gotLink, want)
		}
	}

	// NUL byte path returns 0 safely.
	if gotNul := RecursiveDirectoryBytes(dir+"\x00evil", nil); gotNul != 0 {
		t.Fatalf("expected 0 for NUL path, got %d", gotNul)
	}
}

func TestMyGenomesTransformsParity(t *testing.T) {
	// 1. MajorBuild parity
	builds := []string{"hg19", "hs37d5", "GRCh37", "hg38", "hs38DH", "GRCh38", "t2t", "chm13v2.0", "T2Tv20", "hg002", "THGv27", "pr1", "THG1243v3", "dog", ""}
	wantLabels := []string{"37", "37", "37", "38", "38", "38", "T1", "T1", "T1", "T2", "T2", "T3", "T3", "dog", ""}
	for i, b := range builds {
		if got := MajorBuild(b).Label; got != wantLabels[i] {
			t.Fatalf("MajorBuild(%q).Label = %q, want %q", b, got, wantLabels[i])
		}
	}
	if MajorBuild("t2t").Name != "T2T-CHM13 (aka T2T-HS1)" || MajorBuild("hg002").Name != "T2T-HG002" || MajorBuild("pr1").Name != "T2T-PR1" {
		t.Fatalf("unexpected T2T full names: %+v %+v %+v", MajorBuild("t2t"), MajorBuild("hg002"), MajorBuild("pr1"))
	}

	// 2. entries() parity (including WES depth + singlets)
	entriesJSON := `{
		"schema": "wgsextract.result/1",
		"details": {
			"entries": [
				{
					"id": "AB12345", "name": "Joe Bloggs", "sample_id": "AB12345", "sex": "Male",
					"build": "hg38", "depth": "31.5", "files": 3, "size": 1500000000,
					"folder": "/lib/AB12345", "outputs": 2, "missing": false,
					"microarray": "/lab/AB12345_23andMe.txt",
					"roles": {"alignment": true, "vcf": true, "fastq": false, "microarray": true, "fasta": false},
					"primary": {"alignment": "/lab/AB12345.bam", "vcf": "/lab/AB12345.vcf.gz"}
				},
				{
					"id": "CD67890", "name": "", "files": 1, "size": 640000000,
					"folder": "/lib/CD67890", "outputs": 0, "missing": true,
					"depth": "2.4", "sequencing_type": "WES", "wes_depth": "121.3",
					"roles": {}, "primary": {}
				}
			],
			"singlets": {"id": "Microarray Singlets", "testers": 2, "files": 3, "size": 45000000}
		}
	}`
	res, err := ApplyTransform("mygenomes", "transforms/mygenomes.mjs", "entries", []byte(entriesJSON))
	if err != nil {
		t.Fatalf("entries: %v", err)
	}
	rows := res["rows"].([]map[string]any)
	if len(rows) != 3 {
		t.Fatalf("expected 3 rows, got %d", len(rows))
	}
	joe := rows[0]
	joeVals := joe["values"].(map[string]any)
	if joe["title"] != "Joe Bloggs" || joeVals["file_types"] != "BAM/CRAM · VCF · RAW" || joeVals["size"] != "1.5 GB" || joeVals["depth"] != "31.5x" || joeVals["build"] != "38" || joeVals["build_name"] != "GRCh38" {
		t.Fatalf("unexpected joe row: %+v", joe)
	}
	wes := rows[1]
	wesVals := wes["values"].(map[string]any)
	if wes["title"] != "CD67890" || wesVals["depth"] != "121.3x WES" || len(wes["tags"].([]map[string]any)) != 1 {
		t.Fatalf("unexpected wes row: %+v", wes)
	}
	sing := rows[2]
	singVals := sing["values"].(map[string]any)
	if sing["id"] != "Microarray Singlets" || singVals["kind"] != "singlets" || singVals["testers"] != "2" || singVals["file_types"] != "RAW" {
		t.Fatalf("unexpected singlets row: %+v", sing)
	}

	// 3. files() parity
	filesJSON := `{
		"schema": "wgsextract.result/1",
		"details": {
			"id": "AB12345", "kind": "genome", "name": "Joe Bloggs", "sample_id": "AB12345",
			"build": "hg38", "files": 2, "size": 900, "folder": "/lib/AB12345",
			"primary": {"alignment": "/lab/AB12345.bam"},
			"file_list": [
				{"path": "/lab/AB12345.bam", "role": "alignment", "origin": "lab", "size": 800, "stats": {"build": "hg38", "depth": 31.5, "reads_m": 702.3}},
				{"path": "/lib/AB12345/AB12345_chrY.vcf", "role": "vcf", "origin": "generated", "size": 100, "exists": false},
				{"path": "/lab/a.cram", "role": "alignment", "origin": "lab", "size": 1},
				{"path": "/lab/b.CRAM.zip", "role": "alignment", "origin": "lab", "size": 1},
				{"path": "/lab/c.sam", "role": "alignment", "origin": "lab", "size": 1},
				{"path": "/lab/f_stats.csv", "role": "other", "origin": "lab", "size": 1},
				{"path": "/lab/g.dat", "role": "other", "origin": "lab", "size": 1},
				{"path": "/lab/h.txt", "role": "other", "origin": "lab", "size": 1, "online_only": true}
			]
		}
	}`
	fres, err := ApplyTransform("mygenomes", "transforms/mygenomes.mjs", "files", []byte(filesJSON))
	if err != nil {
		t.Fatalf("files: %v", err)
	}
	frows := fres["rows"].([]map[string]any)
	gotKinds := make([]string, len(frows))
	for i, r := range frows {
		gotKinds[i] = r["values"].(map[string]any)["kind"].(string)
	}
	wantKinds := []string{"BAM", "VCF", "CRAM", "CRAM", "SAM", "Report", "", ""}
	if !reflect.DeepEqual(gotKinds, wantKinds) {
		t.Fatalf("file kinds = %v, want %v", gotKinds, wantKinds)
	}
	if frows[0]["values"].(map[string]any)["folder"] != "/lab" || frows[0]["values"].(map[string]any)["reads"] != "702.3 M" {
		t.Fatalf("unexpected row[0] values: %+v", frows[0]["values"])
	}
	facts := fres["facts"].([]map[string]any)
	if len(facts) != 5 || facts[2]["label"] != "Build" || facts[2]["value"] != "38: GRCh38" {
		t.Fatalf("unexpected facts: %+v", facts)
	}

	// 4. proposals() parity
	propJSON := `{
		"details": {
			"entries": [{
				"key": "ab12345", "name": "AB12345", "kind": "genome", "sample_id": "AB12345",
				"existing": "AB12345", "folder": "/lab", "other_names": ["Joe", "J.B."],
				"files": [
					{"role": "alignment", "origin": "lab", "size": 1000},
					{"role": "vcf", "origin": "generated", "size": 500}
				]
			}],
			"singlets": [{
				"key": "ann", "name": "Ann Smith", "kind": "microarray", "folder": "/micro",
				"files": [{"role": "microarray", "origin": "generated", "size": 100}]
			}]
		}
	}`
	pres, err := ApplyTransform("mygenomes", "transforms/mygenomes.mjs", "proposals", []byte(propJSON))
	if err != nil {
		t.Fatalf("proposals: %v", err)
	}
	prows := pres["rows"].([]map[string]any)
	if len(prows) != 2 {
		t.Fatalf("expected 2 proposal rows, got %d", len(prows))
	}
	p0v := prows[0]["values"].(map[string]any)
	if p0v["files"] != "2 (1 lab, 1 gen)" || p0v["kinds"] != "BAM/CRAM, VCF" || p0v["size"] != "1.5 KB" || prows[0]["tooltip"] != "Joe, J.B." {
		t.Fatalf("unexpected proposal[0]: %+v", prows[0])
	}
	p1v := prows[1]["values"].(map[string]any)
	if p1v["files"] != "1 (gen)" || p1v["kinds"] != "RAW" {
		t.Fatalf("unexpected proposal[1]: %+v", prows[1])
	}

	// Missing details returns CLI error message when present.
	if _, err := ApplyTransform("mygenomes", "transforms/mygenomes.mjs", "entries", []byte(`{"error":{"message":"library locked"}}`)); err == nil || !strings.Contains(err.Error(), "library locked") {
		t.Fatalf("expected 'library locked' error, got %v", err)
	}
}

func TestReferenceGenomesTransformsParity(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "hg38.fa.gz"), bytes.Repeat([]byte("x"), 4096), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "hg38.fa.gz.fai"), bytes.Repeat([]byte("y"), 1024), 0o644); err != nil {
		t.Fatal(err)
	}

	doc := map[string]any{
		"schema": "wgsextract.result/1",
		"details": map[string]any{
			"library":     filepath.Dir(dir),
			"genomes_dir": dir,
			"genomes": []any{
				map[string]any{"code": "hs37d5", "tag": "1K37g", "source": "GitHub", "label": "hs37d5 (Dante) (GitHub) (Rec)", "file": "hs37d5.fa.gz", "description": "hs37d5 (1K Genome; @US NIH)", "sn_count": json.Number("86"), "status": "installed"},
				map[string]any{"code": "hs37d5", "tag": "1K37g", "source": "NIH-Alt", "label": "hs37d5 (Dante) (NIH) (Rec)", "file": "hs37d5.fa.gz", "status": "installed"},
				map[string]any{"code": "T2Tv20", "tag": "T2T CHM13", "source": "AWS", "label": "T2T CHM13 v2.0 (masked Y PAR) (Rec)", "file": "chm13v2.0_maskedY.fa.gz", "status": "unindexed", "y_par_masked": true},
				map[string]any{"code": "THGySeqp", "tag": "T2T HG002", "source": "GitHub", "label": "hg38+HG002 Y v2 (by YSEQ)", "file": "hg38_CP086569.fasta.gz", "status": "incomplete", "y_par_masked": false},
				map[string]any{"code": "GSD", "source": "GitHub", "label": "UU_Cfam_GSD_1.0 (Canis lupus familiaris)", "file": "GSD.fna.gz", "status": "missing"},
			},
		},
	}

	optsRes, err := ReferenceGenomesOptions(doc)
	if err != nil {
		t.Fatalf("options: %v", err)
	}
	opts := optsRes["options"].([]map[string]any)
	if len(opts) != 2 || opts[0]["selected"] != true || opts[0]["id"] != filepath.Join(dir, "hs37d5.fa.gz") || opts[1]["status"] != "unindexed" {
		t.Fatalf("unexpected options: %+v", opts)
	}
	if _, hasSel := opts[1]["selected"]; hasSel {
		t.Fatalf("only first option should have selected=true: %+v", opts[1])
	}

	itemsRes, err := ReferenceGenomesItems(doc)
	if err != nil {
		t.Fatalf("items: %v", err)
	}
	items := itemsRes["items"].([]map[string]any)
	if len(items) != 5 {
		t.Fatalf("expected 5 items, got %d", len(items))
	}
	if items[0]["title"] != "hs37d5 (Dante)" || items[1]["title"] != "hs37d5 (Dante)" || items[4]["title"] != "UU_Cfam_GSD_1.0 (Canis lupus)" {
		t.Fatalf("unexpected cleaned titles: %q %q %q", items[0]["title"], items[1]["title"], items[4]["title"])
	}
	if items[4]["values"].(map[string]any)["tag"] != "Dog" || items[4]["advancedOnly"] != true {
		t.Fatalf("unexpected GSD row: %+v", items[4])
	}
	if _, adv := items[3]["advancedOnly"]; adv {
		t.Fatalf("THGySeqp itself should not be advancedOnly")
	}
	if len(items[2]["tags"].([]map[string]any)) < 2 || items[2]["tags"].([]map[string]any)[1]["id"] != "y-par-masked" {
		t.Fatalf("expected y-par-masked tag on T2Tv20: %+v", items[2]["tags"])
	}
	if items[3]["tags"].([]map[string]any)[0]["id"] != "y-par-unmasked" || items[3]["tags"].([]map[string]any)[0]["style"] != "danger" {
		t.Fatalf("expected y-par-unmasked danger tag: %+v", items[3]["tags"])
	}
	for _, row := range items {
		tip := row["tooltip"].(string)
		if !strings.Contains(tip, "Source: http") || !strings.Contains(tip, "Organization: ") || !strings.Contains(tip, "License: ") {
			t.Fatalf("row %v missing provenance in tooltip: %q", row["id"], tip)
		}
	}
	facts := itemsRes["facts"].([]map[string]any)
	if len(facts) != 1 || facts[0]["label"] != "Storage used" || facts[0]["value"] != "5.0 KB" {
		t.Fatalf("unexpected facts: %+v", facts)
	}

	// Missing genomes fails.
	if _, err := ReferenceGenomesOptions(map[string]any{"details": map[string]any{}}); err == nil || !strings.Contains(err.Error(), "printed no genome list") {
		t.Fatalf("expected error on missing genomes, got %v", err)
	}
}

func TestReferenceDataTransformParityAndConfinement(t *testing.T) {
	root := t.TempDir()
	outside := t.TempDir()
	downloads := filepath.Join(root, "downloads")
	customGenomes := filepath.Join(root, "custom-genomes")
	jartools := filepath.Join(root, "jartools")
	for _, d := range []string{downloads, customGenomes, jartools} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	dbsnpVcf := filepath.Join(downloads, "dbsnp_common_hg38.vcf.gz")
	dbsnpTbi := dbsnpVcf + ".tbi"
	dbsnpSqlite := filepath.Join(downloads, "dbsnp_common_hg38.rsid.sqlite")
	_ = os.WriteFile(dbsnpVcf, make([]byte, 2048), 0o644)
	_ = os.WriteFile(dbsnpTbi, make([]byte, 512), 0o644)
	_ = os.WriteFile(dbsnpSqlite, make([]byte, 1024), 0o644)
	_ = os.WriteFile(filepath.Join(downloads, "genes_hg38.tsv"), make([]byte, 4096), 0o644)
	_ = os.WriteFile(filepath.Join(downloads, "cytobands_hg38.tsv"), make([]byte, 2048), 0o644)
	_ = os.WriteFile(filepath.Join(customGenomes, "hg38.fa.gz"), make([]byte, 100_000), 0o644)
	_ = os.WriteFile(filepath.Join(jartools, "DISCVRSeq.jar"), make([]byte, 50_000), 0o644)

	// Symlink escaping refRoot for cytobands_hg19.tsv must be blocked by confined.OpenRoot!
	if runtime.GOOS != "windows" {
		ext := filepath.Join(outside, "cytobands_hg19.tsv")
		_ = os.WriteFile(ext, make([]byte, 2048), 0o644)
		_ = os.Symlink(ext, filepath.Join(downloads, "cytobands_hg19.tsv"))
	}

	doc := map[string]any{
		"details": map[string]any{
			"referenceLibrary":       map[string]any{"path": root, "exists": true},
			"referenceGenomeLibrary": map[string]any{"path": customGenomes, "exists": true},
			"bootstrap":              map[string]any{"installed": true, "installedVersion": "0.0.1", "availableVersion": "1.2.3", "updateAvailable": true, "downloadBytes": float64(5 * 1024 * 1024)},
			"geneMap":                map[string]any{"installed": true},
			"dbsnp": map[string]any{
				"hg38": map[string]any{"vcf": dbsnpVcf, "rsidIndex": dbsnpSqlite, "installed": true},
				"t2t":  map[string]any{"installed": true, "installedRelease": "151", "updateAvailable": true},
				"hg19": map[string]any{"vcf": "", "rsidIndex": "", "installed": false},
			},
			"vepCache": map[string]any{"versions": []any{"116_GRCh38"}},
		},
	}

	res, err := ReferenceDataItems(doc)
	if err != nil {
		t.Fatalf("ReferenceDataItems: %v", err)
	}
	items := res["items"].([]map[string]any)
	if len(items) != 20 {
		t.Fatalf("expected 20 ref data rows, got %d", len(items))
	}
	byID := make(map[string]map[string]any, len(items))
	seenMissing := false
	for _, row := range items {
		byID[row["id"].(string)] = row
		if row["status"] == "missing" {
			seenMissing = true
		} else if seenMissing {
			t.Fatalf("installed row %v appeared after missing row", row["id"])
		}
		tip := row["tooltip"].(string)
		if !strings.Contains(tip, "Source: http") || !strings.Contains(tip, "Organization: ") || !strings.Contains(tip, "License: ") {
			t.Fatalf("row %v missing provenance in tooltip: %q", row["id"], tip)
		}
	}

	if byID["bootstrap"]["status"] != "update-available" || byID["bootstrap"]["values"].(map[string]any)["version"] != "v0.0.1 / v1.2.3" || byID["bootstrap"]["values"].(map[string]any)["size"] != "5.0 MiB" {
		t.Fatalf("unexpected bootstrap row: %+v", byID["bootstrap"])
	}
	if byID["dbsnp-t2t"] == nil {
		t.Fatalf("expected dbsnp-t2t split row")
	}
	if byID["dbsnp-hg38"]["values"].(map[string]any)["size"] != "3.5 KB" {
		t.Fatalf("unexpected dbsnp-hg38 size: %+v", byID["dbsnp-hg38"]["values"])
	}
	if byID["clinvar"]["advancedOnly"] != true {
		t.Fatalf("expected clinvar advancedOnly=true")
	}
	facts := res["facts"].([]map[string]any)
	if len(facts) != 1 || facts[0]["value"] != "9.5 KB" {
		t.Fatalf("expected Storage used 9.5 KB (excluding genomes & jartools), got %+v", facts)
	}
	if res["displayPaths"].(map[string]any)["ref_path"] != root {
		t.Fatalf("unexpected displayPaths: %+v", res["displayPaths"])
	}
}

func TestToolsListStorageEmptyAndCancelled(t *testing.T) {
	app := t.TempDir()
	t.Setenv("WGSEXTRACT_APP_DIR", app)
	if err := os.MkdirAll(filepath.Join(app, ".pixi", "envs", "default"), 0o755); err != nil {
		t.Fatal(err)
	}
	raw := []byte(`{"details":{"tools":[{"status":"missing","environment":"gatk"}]}}`)
	if value, err := ToolsListStorage(t.Context(), raw); err != nil || value != "" {
		t.Fatalf("empty default and uninstalled optional environment: got %q, err=%v", value, err)
	}
	// An installed tool may be on PATH in another environment. Its named
	// environment need not exist, but a missing explicit target is an error.
	for _, name := range []string{"default", "gatk"} {
		path := filepath.Join(app, ".pixi", "envs", name, "bin", "gatk")
		doc, err := json.Marshal(map[string]any{"details": map[string]any{"tools": []any{
			map[string]any{"environment": "gatk", "status": "installed", "path": path},
		}}})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := ToolsListStorage(t.Context(), doc); (err != nil) != (name == "gatk") {
			t.Fatalf("tool under %s: unexpected storage error %v", name, err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := ToolsListStorage(ctx, raw); err != context.Canceled {
		t.Fatalf("cancelled walk: got %v", err)
	}
}

func TestToolsTransformsParity(t *testing.T) {
	tempRoot := t.TempDir()
	defaultEnv := filepath.Join(tempRoot, ".pixi", "envs", "default")
	gatkEnv := filepath.Join(tempRoot, ".pixi", "envs", "gatk")
	jarDir := filepath.Join(tempRoot, "reference", "jartools")
	doradoDir := filepath.Join(jarDir, "dorado", "bin")
	for _, d := range []string{filepath.Join(defaultEnv, "bin"), filepath.Join(gatkEnv, "bin"), doradoDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	sharedLib := filepath.Join(defaultEnv, "bin", "shared.so")
	_ = os.WriteFile(sharedLib, make([]byte, 4096), 0o644)
	if runtime.GOOS != "windows" {
		_ = os.Link(sharedLib, filepath.Join(gatkEnv, "bin", "shared.so"))
	}
	_ = os.WriteFile(filepath.Join(gatkEnv, "bin", "gatk.bin"), make([]byte, 2048), 0o644)
	discvrJar := filepath.Join(jarDir, "DISCVRSeq-1.0.jar")
	_ = os.WriteFile(discvrJar, make([]byte, 1024), 0o644)
	doradoBin := filepath.Join(doradoDir, "dorado")
	_ = os.WriteFile(doradoBin, make([]byte, 3072), 0o644)

	t.Setenv("WGSEXTRACT_APP_DIR", tempRoot)

	doc := map[string]any{
		"details": map[string]any{
			"host": map[string]any{
				"os": "Linux 6.12", "architecture": "x64",
				"cpu_cores": json.Number("8"), "cpu_threads": json.Number("16"),
				"memory_total":     float64(64 * 1024 * 1024 * 1024),
				"memory_available": float64(40 * 1024 * 1024 * 1024),
				"disks": []any{
					map[string]any{
						"used_for": []any{"workspace", "temporary files"},
						"free":     2.5 * 1024 * 1024 * 1024 * 1024,
						"total":    4.0 * 1024 * 1024 * 1024 * 1024,
					},
				},
			},
			"tools": []any{
				map[string]any{"name": "sambamba", "group": "optional", "status": "unavailable", "note": "Linux only"},
				map[string]any{"name": "plink2", "group": "optional", "status": "missing", "note": "Install manually"},
				map[string]any{"name": "gatk", "group": "optional", "status": "installed", "path": `pixi run --manifest-path "` + filepath.Join(tempRoot, "pixi.toml") + `" -e gatk gatk`, "environment": "gatk", "can_uninstall": true},
				map[string]any{"name": "discvrseq", "group": "optional", "status": "installed", "path": `/usr/bin/java -jar "` + discvrJar + `"`, "environment": "jartools", "can_uninstall": true, "used_by": []any{"qc vcf"}},
				map[string]any{"name": "dorado", "group": "optional", "status": "missing", "path": doradoBin, "environment": "jartools", "can_install": true, "license_acceptance_required": true, "license": map[string]any{"name": "ONT v2", "terms": "research", "url": "https://example.org/ont"}},
				map[string]any{"name": "bcftools", "group": "mandatory", "status": "installed", "path": "/env/bin/bcftools", "runtime": "pixi", "version": "bcftools 1.21"},
				map[string]any{"name": "samtools", "group": "mandatory", "status": "missing"},
				map[string]any{"name": "java", "group": "optional", "status": "installed", "path": "/usr/bin/java", "runtime": "native"},
				map[string]any{"name": "WGSExtract-cli", "group": "mandatory", "status": "installed", "path": "/env/bin/wgsextract", "runtime": "pixi", "version": "wgsextract 0.12.0"},
				map[string]any{"name": "wgse-deepvariant", "group": "optional", "status": "missing", "can_install": true},
				map[string]any{"name": "run_deepvariant", "group": "optional", "status": "missing", "note": "Docker"},
			},
		},
	}

	res, err := ToolsItems(doc)
	if err != nil {
		t.Fatalf("ToolsItems: %v", err)
	}
	items := res["items"].([]map[string]any)
	// Order: WGSExtract-cli -> mandatory (bcftools, samtools) -> pre-installed (java) -> optional alphabetical
	// deepvariant (run_deepvariant), deepvariant-WGSE (wgse-deepvariant), discvrseq, dorado, gatk, plink2, sambamba
	gotIDs := make([]string, len(items))
	byID := make(map[string]map[string]any, len(items))
	for i, row := range items {
		id := row["id"].(string)
		gotIDs[i] = id
		byID[id] = row
	}
	wantIDs := []string{
		"WGSExtract-cli", "bcftools", "samtools",
		"java",
		"run_deepvariant", "wgse-deepvariant", "discvrseq", "dorado", "gatk", "plink2", "sambamba",
	}
	if !reflect.DeepEqual(gotIDs, wantIDs) {
		t.Fatalf("tool order = %v, want %v", gotIDs, wantIDs)
	}
	if byID["samtools"]["tags"].([]map[string]any)[0]["id"] != "mandatory-missing" {
		t.Fatalf("expected mandatory-missing tag for missing mandatory tool: %+v", byID["samtools"]["tags"])
	}
	if byID["dorado"]["values"].(map[string]any)["action"] != "install-licensed" ||
		byID["gatk"]["values"].(map[string]any)["action"] != "uninstall" ||
		byID["plink2"]["values"].(map[string]any)["action"] != "manual" ||
		byID["sambamba"]["values"].(map[string]any)["action"] != "unavailable" ||
		byID["wgse-deepvariant"]["values"].(map[string]any)["action"] != "install" {
		t.Fatalf("unexpected tool actions")
	}
	if byID["wgse-deepvariant"]["title"] != "deepvariant-WGSE" || byID["run_deepvariant"]["title"] != "deepvariant" {
		t.Fatalf("unexpected deepvariant display names")
	}

	facts := res["facts"].([]map[string]any)
	if len(facts) != 6 {
		t.Fatalf("expected 6 facts (5 host + 1 storage), got %+v", facts)
	}
	if facts[3]["value"] != "64.0 GiB total, 40.0 GiB available" || facts[4]["value"] != "2.50 TiB of 4.00 TiB (workspace, temporary files)" {
		t.Fatalf("unexpected host facts: %+v", facts)
	}
	if runtime.GOOS != "windows" {
		// default: 4.0 KB, optional: gatk(2048, shared.so deduped) + discvr(1024) + dorado(3072) = 6144 = 6.0 KB, total = 10.0 KB
		if facts[5]["label"] != "Tools storage" || facts[5]["value"] != "10.0 KB (default: 4.0 KB, optional: 6.0 KB)" {
			t.Fatalf("unexpected Tools storage fact: %+v", facts[5])
		}
	}

	// toolStatus()
	statusRes, err := ToolsToolStatus(doc)
	if err != nil {
		t.Fatalf("ToolsToolStatus: %v", err)
	}
	stMap := statusRes["tools"].(map[string]any)
	if stMap["dorado"].(map[string]any)["canInstall"] != true || stMap["sambamba"].(map[string]any)["status"] != "unavailable" {
		t.Fatalf("unexpected toolStatus: %+v", stMap)
	}

	// provenance() via ApplyTransform
	provRes, err := ApplyTransform("tools", "transforms/tools.mjs", "provenance", []byte(`["samtools","unknown-tool"]`))
	if err != nil {
		t.Fatalf("provenance: %v", err)
	}
	provTools := provRes["tools"].(map[string]any)
	samProv := provTools["samtools"].(Provenance)
	unkProv := provTools["unknown-tool"].(Provenance)
	if !strings.Contains(samProv.Source, "htslib.org") || !strings.Contains(unkProv.Summary, "optional") {
		t.Fatalf("unexpected provenance: %+v %+v", samProv, unkProv)
	}
}

func TestRegistryMalformedAndBoundedInputs(t *testing.T) {
	// Malformed JSON
	if _, err := ApplyTransform("test", "transforms/coverage-status.mjs", "values", []byte("{bad")); err == nil || !strings.Contains(err.Error(), "valid JSON") {
		t.Fatalf("expected invalid JSON error, got %v", err)
	}
	// Trailing JSON tokens
	if _, err := ApplyTransform("test", "transforms/coverage-status.mjs", "values", []byte(`{}{} `)); err == nil {
		t.Fatalf("expected trailing tokens error")
	}
	// Unknown module / export
	if _, err := ApplyTransform("test", "transforms/unknown.mjs", "items", []byte(`{}`)); err == nil || !strings.Contains(err.Error(), "has no function") {
		t.Fatalf("expected unknown transform error, got %v", err)
	}
	// Oversized input rejected before decoding
	oversized := bytes.Repeat([]byte(" "), MaxTransformInputBytes+1)
	if _, err := ApplyTransform("test", "transforms/coverage-status.mjs", "values", oversized); err == nil || !strings.Contains(err.Error(), "limit") {
		t.Fatalf("expected size limit error, got %v", err)
	}
	// HasBuiltinTransform normalizes leading ./ and Windows backslashes
	if !HasBuiltinTransform(`./transforms\tools.mjs`, "items") {
		t.Fatalf("expected HasBuiltinTransform to match normalized path")
	}
	if HasBuiltinTransform("transforms/tools.mjs", "evil") {
		t.Fatalf("unexpected match for non-existent export")
	}
}

func Test2969ToolsItemsHidesUnknownVersion(t *testing.T) {
	for _, version := range []string{"Unknown", "Available"} {
		doc := map[string]any{"details": map[string]any{
			"tools": []any{
				map[string]any{"name": "cnvpytor", "group": "optional", "status": "installed", "version": version},
			}}}
		result, err := ToolsItems(doc)
		if err != nil {
			t.Fatal(err)
		}
		row := result["items"].([]map[string]any)[0]
		if got := row["values"].(map[string]any)["details"]; got != "" {
			t.Fatalf("details = %q; want empty", got)
		}
		if row["status"] != "installed" {
			t.Fatalf("status = %v", row["status"])
		}
	}
}

func TestM28ExactDiskEntryBudget(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "file"), []byte("123"), 0600); err != nil {
		t.Fatal(err)
	}
	walk := diskUsageWalk{ctx: context.Background()}
	if got := walk.directoryBytes(dir, &DiskUsageOptions{MaxEntries: 1}, false); got != 3 || walk.err != nil {
		t.Fatalf("got %d, %v", got, walk.err)
	}
	if err := os.WriteFile(filepath.Join(dir, "second"), []byte("456"), 0600); err != nil {
		t.Fatal(err)
	}
	walk = diskUsageWalk{ctx: context.Background()}
	walk.directoryBytes(dir, &DiskUsageOptions{MaxEntries: 1}, false)
	if walk.err == nil {
		t.Fatal("truncated walk reported complete")
	}
}

func TestM28ReferencePackRows(t *testing.T) {
	doc := map[string]any{"details": map[string]any{
		"referenceLibrary": map[string]any{"path": t.TempDir(), "exists": true},
		"yleaf":            map[string]any{"installed": true}, "haplogrep": map[string]any{"installed": true},
		"ancestry": map[string]any{"installed": true, "updateAvailable": true, "installedVersion": "v1", "availableVersion": "v2"},
	}}
	result, err := ReferenceDataItems(doc)
	if err != nil {
		t.Fatal(err)
	}
	rows := map[string]map[string]any{}
	for _, row := range result["items"].([]map[string]any) {
		rows[row["id"].(string)] = row
	}
	for _, id := range []string{"yleaf-tables", "haplogrep-trees"} {
		if rows[id] == nil {
			t.Errorf("missing %s", id)
		}
	}
	if rows["ancestry-reference"]["status"] != "update-available" || rows["ancestry-reference"]["values"].(map[string]any)["version"] != "v1 / v2" {
		t.Errorf("ancestry metadata: %v", rows["ancestry-reference"])
	}
}

func TestM28PackVersionKeepsDescriptiveFallback(t *testing.T) {
	for _, versions := range []map[string]any{
		{"installedVersion": "1", "availableVersion": "1", "updateAvailable": false},
		{"availableVersion": "1"},
		{"installedVersion": "1"},
	} {
		if got := packVersion(versions, "v1 (K=7, K=12)"); got != "v1 (K=7, K=12)" {
			t.Errorf("version = %q", got)
		}
	}
}
