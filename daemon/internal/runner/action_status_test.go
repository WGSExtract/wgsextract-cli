package runner

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"os"
	"path/filepath"
	"testing"
)

func TestClassifyContigGroup(t *testing.T) {
	cases := []struct {
		name string
		want contigGroup
	}{
		{"chr1", contigAutosome},
		{"22", contigAutosome},
		{"NC_000006.12", contigAutosome},
		{"NC_060925.1", contigAutosome},
		{"chrX", contigOther},
		{"X", contigOther},
		{"chrY", contigChrY},
		{"Y", contigChrY},
		{"NC_000024.10", contigChrY},
		{"chrM", contigChrM},
		{"MT", contigChrM},
		{"rCRS", contigChrM},
		{"NC_012920.1", contigChrM},
		{"chrUn_gl000220", contigOther},
	}
	for _, tc := range cases {
		if got := classifyContigGroup(tc.name); got != tc.want {
			t.Errorf("classifyContigGroup(%q) = %v, want %v", tc.name, got, tc.want)
		}
	}
}

func TestReadBAMIndexActiveRefIDs(t *testing.T) {
	dir := t.TempDir()
	baiPath := filepath.Join(dir, "sample.bam.bai")

	// Build a minimal valid BAI\x01 with 3 refs:
	// ref 0 (chr1): metadata bin 37450 with n_mapped=0 -> inactive
	// ref 1 (chrY): metadata bin 37450 with n_mapped=4200 -> active
	// ref 2 (chrM): no bins -> inactive
	var buf bytes.Buffer
	buf.WriteString("BAI\x01")
	_ = binary.Write(&buf, binary.LittleEndian, int32(3)) // n_ref

	// ref 0: 1 bin (37450), 2 chunks, n_mapped=0
	_ = binary.Write(&buf, binary.LittleEndian, int32(1))
	_ = binary.Write(&buf, binary.LittleEndian, uint32(37450))
	_ = binary.Write(&buf, binary.LittleEndian, int32(2))
	_ = binary.Write(&buf, binary.LittleEndian, uint64(0))
	_ = binary.Write(&buf, binary.LittleEndian, uint64(0))
	_ = binary.Write(&buf, binary.LittleEndian, uint64(0)) // n_mapped
	_ = binary.Write(&buf, binary.LittleEndian, uint64(5)) // n_unmapped
	_ = binary.Write(&buf, binary.LittleEndian, int32(0))  // n_intv

	// ref 1: 1 bin (37450), 2 chunks, n_mapped=4200
	_ = binary.Write(&buf, binary.LittleEndian, int32(1))
	_ = binary.Write(&buf, binary.LittleEndian, uint32(37450))
	_ = binary.Write(&buf, binary.LittleEndian, int32(2))
	_ = binary.Write(&buf, binary.LittleEndian, uint64(0))
	_ = binary.Write(&buf, binary.LittleEndian, uint64(0))
	_ = binary.Write(&buf, binary.LittleEndian, uint64(4200)) // n_mapped
	_ = binary.Write(&buf, binary.LittleEndian, uint64(0))    // n_unmapped
	_ = binary.Write(&buf, binary.LittleEndian, int32(0))     // n_intv

	// ref 2: 0 bins
	_ = binary.Write(&buf, binary.LittleEndian, int32(0))
	_ = binary.Write(&buf, binary.LittleEndian, int32(0))

	if err := os.WriteFile(baiPath, buf.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	active, ok := readBAMIndexActiveRefIDs(baiPath, 3)
	if !ok {
		t.Fatal("readBAMIndexActiveRefIDs returned ok=false")
	}
	if _, has0 := active[0]; has0 {
		t.Error("expected ref 0 (0 mapped reads) to be inactive")
	}
	if _, has1 := active[1]; !has1 {
		t.Error("expected ref 1 (4200 mapped reads) to be active")
	}
	if _, has2 := active[2]; has2 {
		t.Error("expected ref 2 (0 bins) to be inactive")
	}
}

func TestReadCRAIAndTBIAndFAI(t *testing.T) {
	dir := t.TempDir()

	// .crai: gzipped lines with ref 1 (chrY) and ref 2 (chrM) only, plus -1 unmapped
	craiPath := filepath.Join(dir, "sample.cram.crai")
	var craiBuf bytes.Buffer
	gz := gzip.NewWriter(&craiBuf)
	_, _ = gz.Write([]byte("1\t100\t500\t0\t0\t128\n2\t1\t16569\t128\t0\t64\n-1\t0\t0\t192\t0\t32\n"))
	_ = gz.Close()
	if err := os.WriteFile(craiPath, craiBuf.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	craiRefs, ok := readCRAIActiveRefIDs(craiPath)
	if !ok || len(craiRefs) != 2 {
		t.Fatalf("readCRAIActiveRefIDs = %v, ok=%v; want {1,2}", craiRefs, ok)
	}

	// .tbi: gzipped TBI\x01 with only chrY
	tbiPath := filepath.Join(dir, "sample.vcf.gz.tbi")
	var rawTBI bytes.Buffer
	rawTBI.WriteString("TBI\x01")
	_ = binary.Write(&rawTBI, binary.LittleEndian, int32(1)) // n_ref
	for i := 0; i < 6; i++ {
		_ = binary.Write(&rawTBI, binary.LittleEndian, int32(0))
	}
	namesBytes := []byte("chrY\x00")
	_ = binary.Write(&rawTBI, binary.LittleEndian, int32(len(namesBytes)))
	rawTBI.Write(namesBytes)
	var tbiBuf bytes.Buffer
	gz2 := gzip.NewWriter(&tbiBuf)
	_, _ = gz2.Write(rawTBI.Bytes())
	_ = gz2.Close()
	if err := os.WriteFile(tbiPath, tbiBuf.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	tbiNames, ok := readTabixContigNames(tbiPath)
	if !ok || len(tbiNames) != 1 || tbiNames[0] != "chrY" {
		t.Fatalf("readTabixContigNames = %v, ok=%v; want [chrY]", tbiNames, ok)
	}

	// .fai for cFASTA with chrM only
	cfaPath := filepath.Join(dir, "sample.cfa.gz")
	if err := os.WriteFile(cfaPath, []byte("dummy"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfaPath+".fai", []byte("chrM\t16569\t6\t60\t61\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	p := InspectContigPresence(context.Background(), cfaPath, func(context.Context, string) (bool, error) { return false, nil })
	if !p.Known || p.HasAutosomes || p.HasChrY || !p.HasChrM {
		t.Fatalf("InspectContigPresence(mt cfa) = %+v; want Known=true HasChrM=true only", p)
	}
}

func TestEvaluateActionStatusesContigs(t *testing.T) {
	dir := t.TempDir()
	// Create a SAM file with only chrY + chrM (no autosomes)
	samPath := filepath.Join(dir, "ymt.sam")
	if err := os.WriteFile(samPath, []byte("@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chrY\tLN:57227415\n@SQ\tSN:chrM\tLN:16569\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	manifest := &BundleManifest{
		Pages: []BundlePage{
			{
				ID: "origins",
				Sections: []PageSection{
					{
						ID: "ancestry",
						Actions: []ActionSpec{
							{
								ID:      "run-admixture",
								Command: &CommandSpec{Executable: "wgsextract", Arguments: []string{"ancestry", "admixture", "--input", "{{bam_path}}"}},
							},
							{
								ID:      "run-yleaf",
								Command: &CommandSpec{Executable: "wgsextract", Arguments: []string{"lineage", "y", "--input", "{{bam_path}}"}},
							},
							{
								ID:      "run-haplogrep",
								Command: &CommandSpec{Executable: "wgsextract", Arguments: []string{"lineage", "mt", "--input", "{{bam_path}}"}},
							},
						},
					},
				},
			},
		},
	}
	refs := []ActionReference{
		{PageID: "origins", SectionID: "ancestry", ActionID: "run-admixture"},
		{PageID: "origins", SectionID: "ancestry", ActionID: "run-yleaf"},
		{PageID: "origins", SectionID: "ancestry", ActionID: "run-haplogrep"},
	}
	cmdCtx := CommandContext{FieldValues: map[string]any{"bam_path": samPath}}
	statuses, err := EvaluateActionStatuses(context.Background(), manifest, nil, refs, cmdCtx, dir, ExistingOutputOptions{
		IsOnlineOnlyPath: func(context.Context, string) (bool, error) { return false, nil },
	})
	if err != nil {
		t.Fatalf("EvaluateActionStatuses: %v", err)
	}
	admix := statuses["origins/ancestry/run-admixture"]
	if admix.UnavailableReason == "" {
		t.Errorf("expected run-admixture to be unavailable on Y+MT SAM, got %+v", admix)
	}
	if y := statuses["origins/ancestry/run-yleaf"]; y.UnavailableReason != "" {
		t.Errorf("expected run-yleaf to be available on Y+MT SAM, got %+v", y)
	}
	if mt := statuses["origins/ancestry/run-haplogrep"]; mt.UnavailableReason != "" {
		t.Errorf("expected run-haplogrep to be available on Y+MT SAM, got %+v", mt)
	}
}

func TestListExistingManifestFilesFindsSubtoolManifests(t *testing.T) {
	outdir := t.TempDir()
	yleafManifestDir := filepath.Join(outdir, "yleaf", "manifests")
	if err := os.MkdirAll(yleafManifestDir, 0o755); err != nil {
		t.Fatal(err)
	}
	mf := filepath.Join(yleafManifestDir, "hg_prediction.hg.manifest.json")
	if err := os.WriteFile(mf, []byte(`{}`), 0o600); err != nil {
		t.Fatal(err)
	}
	got := listExistingManifestFiles(outdir)
	if len(got) != 1 || got[0] != mf {
		t.Fatalf("listExistingManifestFiles(%q) = %v; want [%s]", outdir, got, mf)
	}
}

func TestActionStatusKeyDistinguishesRowControls(t *testing.T) {
	a := ActionReference{PageID: "p", SectionID: "s", ControlID: "a", ActionID: "run"}
	b := a
	b.ControlID = "b"
	if ActionStatusKey(a) == ActionStatusKey(b) {
		t.Fatal("row controls share status key")
	}
}

func TestReadBAMIndexRejectsMissingLinearIntervals(t *testing.T) {
	var b bytes.Buffer
	b.WriteString("BAI\x01")
	for _, v := range []int32{1, 0, 1} {
		if err := binary.Write(&b, binary.LittleEndian, v); err != nil {
			t.Fatal(err)
		}
	}
	path := filepath.Join(t.TempDir(), "test.bai")
	if err := os.WriteFile(path, b.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}
	if _, ok := readBAMIndexActiveRefIDs(path, 1); ok {
		t.Fatal("accepted missing linear interval")
	}
}
