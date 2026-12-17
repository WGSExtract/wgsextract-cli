package runner

import (
	"context"
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTailBufferTruncationAndUTF8Boundary(t *testing.T) {
	t.Parallel()
	buf := NewTailBuffer(5)
	if buf.Truncated() {
		t.Fatal("expected initial Truncated() == false")
	}
	// "a€b" -> 'a' (1), '€' (3: E2 82 AC), 'b' (1) = 5 bytes, then "cd" pushes out 'a' and first byte of '€'.
	_, _ = buf.Write([]byte("a€b"))
	if buf.Truncated() || buf.Text() != "a€b" {
		t.Fatalf("unexpected untrimmed state: truncated=%v text=%q", buf.Truncated(), buf.Text())
	}
	_, _ = buf.Write([]byte("cd"))
	if !buf.Truncated() {
		t.Fatal("expected Truncated() == true after overflow")
	}
	// Remaining 5 bytes are [0x82, 0xAC, 'b', 'c', 'd']; leading continuation bytes must be skipped.
	if got := buf.Text(); got != "bcd" {
		t.Fatalf("expected UTF-8 safe tail %q, got %q", "bcd", got)
	}

	// Single write larger than limit.
	buf2 := NewTailBuffer(4)
	_, _ = buf2.Write([]byte("0123456789"))
	if !buf2.Truncated() || buf2.Text() != "6789" {
		t.Fatalf("unexpected large-write tail: truncated=%v text=%q", buf2.Truncated(), buf2.Text())
	}
}

func TestTemplateInterpolationAndValidation(t *testing.T) {
	t.Parallel()
	ctx := CommandContext{
		BundleRootPath: "/bundle",
		FieldValues: map[string]any{
			"input_files": "/data/a.bam\n/data/b.bam",
			"mode":        "fast",
			"picker":      "input_files",
		},
		ConfigValues: map[string]any{
			"out_dir": "/out",
		},
		RowValues: map[string]any{
			"tool": "samtools",
		},
		MultiPathControls: []string{"input_files"},
	}

	cmd := CommandSpec{
		Executable: "{{bundleRoot}}/scripts/run.sh",
		Arguments:  []string{"--primary", "{{input_files}}", "--tool", "{{row.tool}}"},
		OptionalArguments: [][]string{
			{"--extra", "{{input_files.extra}}"},
			{"--missing", "{{not_set}}"},
			{"--out", "{{config.out_dir}}"},
			{"--selected", "{{selectedPath.picker}}"},
		},
	}

	if missing := MissingPlaceholders(cmd, ctx); len(missing) != 0 {
		t.Fatalf("expected no missing required placeholders, got %v", missing)
	}

	rendered := RenderedCommand(cmd, ctx)
	if rendered.Executable != "/bundle/scripts/run.sh" {
		t.Fatalf("unexpected executable %q", rendered.Executable)
	}
	wantArgs := []string{
		"--primary", "/data/a.bam",
		"--tool", "samtools",
		"--extra", "/data/b.bam",
		"--out", "/out",
		"--selected", "/data/a.bam",
	}
	if strings.Join(rendered.Arguments, "|") != strings.Join(wantArgs, "|") {
		t.Fatalf("rendered args = %v, want %v", rendered.Arguments, wantArgs)
	}

	// Missing required placeholder check.
	reqCmd := CommandSpec{Executable: "echo", Arguments: []string{"{{required_input}}"}}
	if missing := MissingPlaceholders(reqCmd, ctx); len(missing) != 1 || missing[0] != "required_input" {
		t.Fatalf("expected missing [required_input], got %v", missing)
	}

	// EvaluateNumeric check.
	if got := EvaluateNumeric("(2 + 3) * 1.5 - 0.5"); math.Abs(got-7.0) > 1e-9 {
		t.Fatalf("EvaluateNumeric got %v, want 7.0", got)
	}
	if got := EvaluateNumeric("1 / 0"); !math.IsNaN(got) {
		t.Fatalf("expected NaN for division by zero, got %v", got)
	}
}

func TestResolveBundlePathRejectsTraversal(t *testing.T) {
	t.Parallel()
	root := t.TempDir()
	if _, err := ResolveBundlePath("../outside.sh", root); err == nil {
		t.Fatal("expected traversal path to be rejected")
	}
	abs := filepath.Join(root, "scripts", "ok.sh")
	if _, err := ResolveBundlePath(abs, root); err == nil {
		t.Fatal("expected absolute path to be rejected")
	}
	safe, err := ResolveBundlePath("scripts/ok.sh", root)
	if err != nil {
		t.Fatalf("expected relative path inside root to succeed: %v", err)
	}
	if !strings.HasPrefix(safe, root) {
		t.Fatalf("resolved path %q not under %q", safe, root)
	}
}

func TestLoadRealWGSExtractManifest(t *testing.T) {
	t.Parallel()
	bundleDir := filepath.Clean(filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract"))
	if _, err := os.Stat(filepath.Join(bundleDir, "manifest.json")); err != nil {
		t.Skipf("WGSExtract example bundle not present at %s: %v", bundleDir, err)
	}
	manifest, err := LoadManifestFromRoot(bundleDir)
	if err != nil {
		t.Fatalf("LoadManifestFromRoot(%s): %v", bundleDir, err)
	}
	if manifest.ID != "wgs-extract" {
		t.Fatalf("manifest.ID = %q, want wgs-extract", manifest.ID)
	}
	if len(manifest.Pages) == 0 {
		t.Fatal("expected manifest pages to be loaded")
	}
	if manifest.JobServer == nil || manifest.JobServer.Command.Executable == "" {
		t.Fatal("expected manifest.JobServer command to be parsed")
	}
	if manifest.Setup == nil || len(manifest.Setup.Steps) == 0 {
		t.Fatal("expected manifest.Setup.Steps to be parsed")
	}
	ds, err := ResolveDataSource(manifest, ManifestLocation{
		PageID:    "tools",
		SectionID: "tool-management",
		ControlID: "tools",
	})
	if err != nil {
		t.Fatalf("ResolveDataSource(tools): %v", err)
	}
	if ds.Transform == nil || ds.Transform.Module != "transforms/tools.mjs" || ds.Transform.Export != "items" {
		t.Fatalf("unexpected tools transform: %+v", ds.Transform)
	}
	if _, err := ResolveActionReference(manifest, ActionReference{
		PageID:    "tools",
		SectionID: "tool-management",
		ControlID: "tools",
		ActionID:  "tool-install",
	}, nil); err != nil {
		t.Fatalf("ResolveActionReference(tool-install): %v", err)
	}
}

func TestFileStateChecksOnlineOnlyBeforeOpening(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	// Create a file with an invalid/unreadable header or valid VCF text; if online-only returns true,
	// FileStateValues MUST NOT open the file or parse its gVCF content.
	gvcfPath := filepath.Join(dir, "sample.vcf")
	content := "##fileformat=VCFv4.2\n##GVCFBlock=1\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
	if err := os.WriteFile(gvcfPath, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}

	var checkedPath string
	vals, err := FileStateValues(context.Background(), CommandContext{
		FieldValues: map[string]any{"vcf_file": gvcfPath},
	}, dir, func(_ context.Context, p string) (bool, error) {
		checkedPath = p
		return true, nil
	})
	if err != nil {
		t.Fatalf("FileStateValues error: %v", err)
	}
	if checkedPath != gvcfPath {
		t.Fatalf("expected online-only check on %q, got %q", gvcfPath, checkedPath)
	}
	if vals["vcf_file.exists"] != "true" || vals["vcf_file.isOnlineOnly"] != "true" {
		t.Fatalf("expected exists=true and isOnlineOnly=true, got %+v", vals)
	}
	// Because it is online-only, content inspection MUST be skipped so isGvcf remains false.
	if vals["vcf_file.isGvcf"] != "false" {
		t.Fatalf("expected isGvcf=false when file is online-only (must not open file), got %q", vals["vcf_file.isGvcf"])
	}

	// Now with online-only == false, it should inspect and detect gVCF.
	valsLocal, err := FileStateValues(context.Background(), CommandContext{
		FieldValues: map[string]any{"vcf_file": gvcfPath},
	}, dir, func(_ context.Context, _ string) (bool, error) {
		return false, nil
	})
	if err != nil {
		t.Fatalf("FileStateValues local error: %v", err)
	}
	if valsLocal["vcf_file.isOnlineOnly"] != "false" || valsLocal["vcf_file.isGvcf"] != "true" {
		t.Fatalf("expected local file isOnlineOnly=false isGvcf=true, got %+v", valsLocal)
	}
}
