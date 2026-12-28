package runner

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestManifestRejectsClientExecutablePlaceholder(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	badManifest := `{
		"id": "bad",
		"pages": [{
			"id": "p1",
			"sections": [{
				"id": "s1",
				"actions": [{
					"id": "a1",
					"command": {"executable": "{{user_exe}}", "arguments": ["ok"]}
				}]
			}]
		}]
	}`
	if err := os.WriteFile(filepath.Join(dir, "manifest.json"), []byte(badManifest), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadManifestFromRoot(dir); !errors.Is(err, ErrUnsafeExecutable) {
		t.Fatalf("expected ErrUnsafeExecutable from LoadManifestFromRoot, got %v", err)
	}

	// RenderedCommand must also never pull client FieldValues into Executable.
	rendered := RenderedCommand(CommandSpec{
		Executable: "{{user_exe}}",
		Arguments:  []string{"{{user_arg}}"},
	}, CommandContext{
		BundleRootPath: dir,
		FieldValues: map[string]any{
			"user_exe": "/bin/sh",
			"user_arg": "hello",
		},
	})
	if rendered.Executable != "" {
		t.Fatalf("expected client FieldValues to be excluded from executable interpolation, got %q", rendered.Executable)
	}
}

func TestOptionInjectionRejectedAndManifestOptionsAllowed(t *testing.T) {
	t.Parallel()
	manifest := &BundleManifest{
		ID: "test",
		Pages: []BundlePage{
			{
				ID: "p1",
				Sections: []PageSection{
					{
						ID: "s1",
						Controls: []ControlSpec{
							{ID: "raw_merge_files", Kind: "path", Multiple: true},
							{ID: "bam_path", Kind: "path"},
							{
								ID:   "multiqc_force",
								Kind: "checkboxGroup",
								Options: []ControlOption{
									{ID: "--force"},
								},
							},
						},
					},
				},
			},
		},
	}

	mergeCmd := CommandSpec{
		Executable: "{{bundleRoot}}/scripts/run-wgsextract.sh",
		Arguments:  []string{"microarray", "merge", "{{raw_merge_files.all}}"},
	}

	// Leading-dash item in path list MUST be rejected.
	err := ValidateRenderedArguments(manifest, mergeCmd, CommandContext{
		BundleRootPath:    "/bundle",
		MultiPathControls: []string{"raw_merge_files"},
		FieldValues: map[string]any{
			"raw_merge_files": "/data/a.txt\n--outdir=/tmp/pwn",
		},
	})
	if !errors.Is(err, ErrUnsafeArgument) {
		t.Fatalf("expected ErrUnsafeArgument for leading-dash item in .all path list, got %v", err)
	}

	// Clean path list MUST pass.
	if err := ValidateRenderedArguments(manifest, mergeCmd, CommandContext{
		BundleRootPath:    "/bundle",
		MultiPathControls: []string{"raw_merge_files"},
		FieldValues: map[string]any{
			"raw_merge_files": "/data/a.txt\n/data/b.txt",
		},
	}); err != nil {
		t.Fatalf("expected clean path list to pass, got %v", err)
	}

	// Manifest-declared option slot (--force) MUST pass for --force and fail for --evil.
	optCmd := CommandSpec{
		Executable: "{{bundleRoot}}/scripts/run-wgsextract.sh",
		Arguments:  []string{"qc", "multiqc", "--input", "{{bam_path}}"},
		OptionalArguments: [][]string{
			{"{{multiqc_force}}"},
		},
	}
	if err := ValidateRenderedArguments(manifest, optCmd, CommandContext{
		BundleRootPath: "/bundle",
		FieldValues:    map[string]any{"bam_path": "/data/sample.bam"},
		CheckedOptions: map[string]string{"multiqc_force": "--force"},
	}); err != nil {
		t.Fatalf("expected manifest-declared --force option to pass, got %v", err)
	}
	if err := ValidateRenderedArguments(manifest, optCmd, CommandContext{
		BundleRootPath: "/bundle",
		FieldValues:    map[string]any{"bam_path": "/data/sample.bam"},
		CheckedOptions: map[string]string{"multiqc_force": "--evil"},
	}); !errors.Is(err, ErrUnsafeArgument) {
		t.Fatalf("expected undeclared --evil option to fail with ErrUnsafeArgument, got %v", err)
	}

	// Leading-dash scalar path value MUST be rejected.
	if err := ValidateRenderedArguments(manifest, optCmd, CommandContext{
		BundleRootPath: "/bundle",
		FieldValues:    map[string]any{"bam_path": "--help"},
	}); !errors.Is(err, ErrUnsafeArgument) {
		t.Fatalf("expected leading-dash bam_path to fail with ErrUnsafeArgument, got %v", err)
	}
}

func TestOnlineOnlyChecksAllListPathsSelectedPathsAndFailsClosed(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	local1 := filepath.Join(dir, "local1.txt")
	cloud2 := filepath.Join(dir, "cloud2.txt")
	if err := os.WriteFile(local1, []byte("ok"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cloud2, []byte("placeholder"), 0o600); err != nil {
		t.Fatal(err)
	}

	pm := NewProcessManager(ProcessManagerOptions{})
	act := ActionSpec{
		ID: "merge",
		Command: &CommandSpec{
			Executable: "echo",
			Arguments:  []string{"merge", "{{raw_merge_files.all}}"},
		},
	}

	// Second path in multi-path list is online-only -> MUST reject even though 1st path is local
	// and RejectOnlineOnlyInputs is NOT explicitly set by caller!
	_, err := RunAction(context.Background(), act, CommandContext{
		BundleRootPath:    dir,
		MultiPathControls: []string{"raw_merge_files"},
		FieldValues: map[string]any{
			"raw_merge_files": local1 + "\n" + cloud2,
		},
	}, dir, pm, nil, ActionOptions{
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return filepath.Clean(p) == filepath.Clean(cloud2), nil
		},
	})
	if !errors.Is(err, ErrOnlineOnlyInput) {
		t.Fatalf("expected ErrOnlineOnlyInput for 2nd path in list, got %v", err)
	}

	// Metadata probe error MUST fail closed.
	_, err = RunAction(context.Background(), act, CommandContext{
		BundleRootPath:    dir,
		MultiPathControls: []string{"raw_merge_files"},
		FieldValues: map[string]any{
			"raw_merge_files": local1,
		},
	}, dir, pm, nil, ActionOptions{
		IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
			return false, errors.New("stat metadata unavailable")
		},
	})
	if !errors.Is(err, ErrOnlineOnlyInput) {
		t.Fatalf("expected fail-closed ErrOnlineOnlyInput on metadata error, got %v", err)
	}

	// selectedPath.* pointing to online-only path MUST also be rejected.
	selAct := ActionSpec{
		ID: "sel",
		Command: &CommandSpec{
			Executable: "echo",
			Arguments:  []string{"--input", "{{selectedPath.picker}}"},
		},
	}
	_, err = RunAction(context.Background(), selAct, CommandContext{
		BundleRootPath: dir,
		FieldValues: map[string]any{
			"picker":   "bam_path",
			"bam_path": cloud2,
		},
	}, dir, pm, nil, ActionOptions{
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return filepath.Clean(p) == filepath.Clean(cloud2), nil
		},
	})
	if !errors.Is(err, ErrOnlineOnlyInput) {
		t.Fatalf("expected ErrOnlineOnlyInput for selectedPath.*, got %v", err)
	}
}

func TestFindExistingOutputAndActionWithForce(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	inputFile := filepath.Join(dir, "sample.bam")
	outDir := filepath.Join(dir, "out")
	if err := os.MkdirAll(filepath.Join(outDir, "manifests"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(inputFile, []byte("bam"), 0o600); err != nil {
		t.Fatal(err)
	}
	past := time.Now().Add(-10 * time.Second)
	_ = os.Chtimes(inputFile, past, past)

	cardFile := filepath.Join(outDir, "coverage.card.html")
	tsvFile := filepath.Join(outDir, "coverage.tsv")
	if err := os.WriteFile(cardFile, []byte("<html>card</html>"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(tsvFile, []byte("col1\n1\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	manifestDoc := map[string]any{
		"schema":    ResultDocumentFormatV1,
		"command":   "qc coverage",
		"status":    "ok",
		"exit_code": 0,
		"inputs": []any{
			map[string]any{"path": inputFile, "role": "input", "size_bytes": 3},
		},
		"outputs": []any{
			map[string]any{"path": cardFile, "role": "result_card", "exists": true},
			map[string]any{"path": tsvFile, "role": "table", "exists": true},
		},
		"provenance": map[string]any{
			"argv":     []any{"qc", "coverage", "--with-bins", "--input", inputFile, "--outdir", outDir},
			"finished": "2026-04-01T00:00:00Z",
		},
	}
	rawMan, _ := json.Marshal(manifestDoc)
	if err := os.WriteFile(filepath.Join(outDir, "manifests", "cov.manifest.json"), rawMan, 0o600); err != nil {
		t.Fatal(err)
	}

	bundleManifest := &BundleManifest{
		ID: "wgs-extract",
		ResultDocument: &ResultDocumentSpec{
			Format:      ResultDocumentFormatV1,
			Executables: []string{"{{bundleRoot}}/scripts/run-wgsextract.sh"},
		},
	}
	action := ActionSpec{
		ID:         "calculate-coverage",
		ResultCard: true,
		Command: &CommandSpec{
			Executable: "{{bundleRoot}}/scripts/run-wgsextract.sh",
			Arguments:  []string{"qc", "coverage", "--with-bins", "--input", "{{bam_path}}", "--outdir", "{{out_dir}}"},
		},
	}
	cmdCtx := CommandContext{
		BundleRootPath: dir,
		FieldValues:    map[string]any{"bam_path": inputFile, "out_dir": outDir},
	}

	res, _, err := FindExistingOutput(context.Background(), bundleManifest, action, cmdCtx, dir, ExistingOutputOptions{})
	if err != nil {
		t.Fatalf("FindExistingOutput: %v", err)
	}
	if res.Kind != "display" || res.CardPath == "" || !strings.HasSuffix(res.CardPath, ".card.html") {
		t.Fatalf("expected kind=display with cardPath, got %+v", res)
	}

	// Without ResultCard -> kind == "already-run".
	actionNoCard := action
	actionNoCard.ResultCard = false
	res2, _, err := FindExistingOutput(context.Background(), bundleManifest, actionNoCard, cmdCtx, dir, ExistingOutputOptions{})
	if err != nil {
		t.Fatalf("FindExistingOutput no-card: %v", err)
	}
	if res2.Kind != "already-run" || len(res2.Outputs) != 1 || res2.Outputs[0] != "coverage.tsv" {
		t.Fatalf("expected kind=already-run with coverage.tsv, got %+v", res2)
	}

	// Newer input invalidates existing output -> kind == "none".
	future := time.Now().Add(10 * time.Second)
	_ = os.Chtimes(inputFile, future, future)
	res3, _, err := FindExistingOutput(context.Background(), bundleManifest, action, cmdCtx, dir, ExistingOutputOptions{})
	if err != nil {
		t.Fatalf("FindExistingOutput stale: %v", err)
	}
	if res3.Kind != "none" {
		t.Fatalf("expected kind=none when input is newer, got %+v", res3)
	}

	// ActionWithForce adds --force for qc multiqc and --restart for reads realign.
	mq := ActionSpec{
		ID: "multiqc",
		Command: &CommandSpec{
			Executable: "{{bundleRoot}}/scripts/run-wgsextract.sh",
			Arguments:  []string{"qc", "multiqc", "--input", inputFile},
		},
		ServerOperation: map[string]any{"operation": "qc/multiqc", "parameters": map[string]any{"input": inputFile}},
	}
	forced, err := ActionWithForce(context.Background(), mq, cmdCtx, dir, nil)
	if err != nil {
		t.Fatalf("ActionWithForce: %v", err)
	}
	renderedForced := RenderedCommand(*forced.Command, cmdCtx)
	if !strings.Contains(strings.Join(renderedForced.Arguments, " "), "--force") {
		t.Fatalf("expected --force appended, got %v", renderedForced.Arguments)
	}
	if params, _ := forced.ServerOperation["parameters"].(map[string]any); params["force"] != true {
		t.Fatalf("expected serverOperation.parameters.force=true, got %+v", forced.ServerOperation)
	}
}

func TestFindExistingOutputSeparatesQuickAndExactCoverage(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	outDir := filepath.Join(dir, "out")
	if err := os.MkdirAll(filepath.Join(outDir, "manifests"), 0o700); err != nil {
		t.Fatal(err)
	}
	inputFile := filepath.Join(dir, "sample.bam")
	if err := os.WriteFile(inputFile, []byte("bam"), 0o600); err != nil {
		t.Fatal(err)
	}
	cardFile := filepath.Join(outDir, "sample.card.html")
	if err := os.WriteFile(cardFile, []byte("<html>card</html>"), 0o600); err != nil {
		t.Fatal(err)
	}
	sampleJSON := filepath.Join(outDir, "sample.bam_samplecvg.json")
	if err := os.WriteFile(sampleJSON, []byte(`{}`), 0o600); err != nil {
		t.Fatal(err)
	}

	// Migrated/server-saved sampled coverage manifest (params.quick = true, no argv).
	migratedSampled := map[string]any{
		"schema":    ResultDocumentFormatV1,
		"command":   "qc coverage",
		"status":    "ok",
		"exit_code": 0,
		"inputs": []any{
			map[string]any{"path": inputFile, "role": "input", "size_bytes": 3},
		},
		"outputs": []any{
			map[string]any{"path": cardFile, "role": "result_card", "exists": true},
			map[string]any{"path": sampleJSON, "role": "table", "exists": true},
		},
		"provenance": map[string]any{
			"params":   map[string]any{"input": inputFile, "quick": true},
			"finished": "2026-04-01T00:00:00Z",
		},
	}
	rawMan, _ := json.Marshal(migratedSampled)
	if err := os.WriteFile(filepath.Join(outDir, "manifests", "sample.manifest.json"), rawMan, 0o600); err != nil {
		t.Fatal(err)
	}

	bundleManifest := &BundleManifest{
		ID: "wgs-extract",
		ResultDocument: &ResultDocumentSpec{
			Format:      ResultDocumentFormatV1,
			Executables: []string{"{{bundleRoot}}/scripts/run-wgsextract.sh"},
		},
	}
	cmdCtx := CommandContext{
		BundleRootPath: dir,
		FieldValues:    map[string]any{"bam_path": inputFile, "out_dir": outDir},
	}

	quickAction := ActionSpec{
		ID:         "coverage-sample",
		ResultCard: true,
		Command: &CommandSpec{
			Executable: "{{bundleRoot}}/scripts/run-wgsextract.sh",
			Arguments:  []string{"qc", "coverage", "--quick", "--input", "{{bam_path}}", "--outdir", "{{out_dir}}"},
		},
	}
	exactAction := ActionSpec{
		ID:         "calculate-coverage",
		ResultCard: true,
		Command: &CommandSpec{
			Executable: "{{bundleRoot}}/scripts/run-wgsextract.sh",
			Arguments:  []string{"qc", "coverage", "--input", "{{bam_path}}", "--outdir", "{{out_dir}}"},
		},
	}

	resQuick, _, err := FindExistingOutput(context.Background(), bundleManifest, quickAction, cmdCtx, dir, ExistingOutputOptions{})
	if err != nil {
		t.Fatalf("FindExistingOutput quick: %v", err)
	}
	if resQuick.Kind != "display" {
		t.Fatalf("expected quick action to reuse migrated sampled manifest, got %+v", resQuick)
	}

	resExact, _, err := FindExistingOutput(context.Background(), bundleManifest, exactAction, cmdCtx, dir, ExistingOutputOptions{})
	if err != nil {
		t.Fatalf("FindExistingOutput exact: %v", err)
	}
	if resExact.Kind != "none" {
		t.Fatalf("expected exact action NOT to reuse sampled quick manifest, got %+v", resExact)
	}
}

func TestVcfIndexExcludedFromExistingOutputReuse(t *testing.T) {
	if _, ok := excludedFullCommands["vcf index"]; !ok {
		t.Fatal("expected vcf index to be excluded from Classic existing-output reuse")
	}
	if _, ok := excludedFullCommands["reads index"]; !ok {
		t.Fatal("expected reads index to remain excluded from Classic existing-output reuse")
	}
}

func TestParamsMatchDistinguishesMultiqcMetricsOnly(t *testing.T) {
	report := parseExistingArgs([]string{"qc", "multiqc", "--input", "/runs"}, 2, "")
	metrics := parseExistingArgs([]string{"qc", "multiqc", "--metrics-only", "--input", "/runs"}, 2, "")

	if paramsMatch(report, map[string]any{"input": "/runs", "metrics_only": true}, "") {
		t.Fatal("qc multiqc report invocation must not match a saved metrics_only run")
	}
	if paramsMatch(metrics, map[string]any{"input": "/runs"}, "") {
		t.Fatal("qc multiqc --metrics-only invocation must not match a saved report run")
	}
	if !paramsMatch(metrics, map[string]any{"input": "/runs", "metrics_only": true}, "") {
		t.Fatal("qc multiqc --metrics-only invocation should match a saved metrics_only run")
	}
}

func TestFindExistingOutputAllowsReusedOutputsOlderThanConfigWhenManifestIsNewer(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	outDir := filepath.Join(dir, "out")
	if err := os.MkdirAll(filepath.Join(outDir, "manifests"), 0o700); err != nil {
		t.Fatal(err)
	}
	inputFile := filepath.Join(dir, "sample.cram")
	if err := os.WriteFile(inputFile, []byte("cram"), 0o600); err != nil {
		t.Fatal(err)
	}
	covFile := filepath.Join(outDir, "sample.cram_coverage.tsv")
	if err := os.WriteFile(covFile, []byte("#rname\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	configFile := filepath.Join(dir, "config.toml")
	if err := os.WriteFile(configFile, []byte("threads = 4\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cardFile := filepath.Join(outDir, "sample.cram_coverage.tsv.card.html")
	if err := os.WriteFile(cardFile, []byte("<html>card</html>"), 0o600); err != nil {
		t.Fatal(err)
	}
	manifestJSON, err := json.Marshal(map[string]any{
		"schema":    "wgsextract.result/1",
		"command":   "qc coverage",
		"status":    "ok",
		"exit_code": 0,
		"inputs":    []any{map[string]any{"path": inputFile, "role": "input", "exists": true}},
		"outputs": []any{
			map[string]any{"path": covFile, "role": "coverage", "exists": true},
			map[string]any{"path": cardFile, "role": "result_card", "exists": true},
		},
		"provenance": map[string]any{
			"argv":     []any{"qc", "coverage", "--with-bins", "--input", inputFile, "--outdir", outDir},
			"finished": "2026-12-27T16:56:16Z",
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	manifestPath := filepath.Join(outDir, "manifests", "sample.cram_coverage.tsv.manifest.json")
	if err := os.WriteFile(manifestPath, manifestJSON, 0o600); err != nil {
		t.Fatal(err)
	}

	now := time.Now()
	_ = os.Chtimes(inputFile, now.Add(-30*time.Second), now.Add(-30*time.Second))
	_ = os.Chtimes(covFile, now.Add(-20*time.Second), now.Add(-20*time.Second))
	_ = os.Chtimes(configFile, now.Add(-10*time.Second), now.Add(-10*time.Second))
	_ = os.Chtimes(cardFile, now, now)
	_ = os.Chtimes(manifestPath, now, now)

	bundleManifest := &BundleManifest{
		ID: "wgs-extract",
		ResultDocument: &ResultDocumentSpec{
			Format:      ResultDocumentFormatV1,
			Executables: []string{"{{bundleRoot}}/scripts/run-wgsextract.sh"},
		},
	}
	action := ActionSpec{
		ID:         "calculate-coverage-shown",
		ResultCard: true,
		Command: &CommandSpec{
			Executable: "{{bundleRoot}}/scripts/run-wgsextract.sh",
			Arguments:  []string{"qc", "coverage", "--with-bins", "--input", "{{bam_path}}", "--outdir", "{{out_dir}}"},
		},
	}
	cmdCtx := CommandContext{
		BundleRootPath: dir,
		FieldValues:    map[string]any{"bam_path": inputFile, "out_dir": outDir},
	}

	res, _, err := FindExistingOutput(context.Background(), bundleManifest, action, cmdCtx, dir, ExistingOutputOptions{ConfigFilePath: configFile})
	if err != nil {
		t.Fatalf("FindExistingOutput: %v", err)
	}
	if res.Kind != "display" || res.CardPath == "" {
		t.Fatalf("expected kind=display when manifest/card are newer than config.toml, got %+v", res)
	}

	// If config.toml is edited after the run finished, it still invalidates the run.
	future := now.Add(10 * time.Second)
	_ = os.Chtimes(configFile, future, future)
	resStale, _, err := FindExistingOutput(context.Background(), bundleManifest, action, cmdCtx, dir, ExistingOutputOptions{ConfigFilePath: configFile})
	if err != nil {
		t.Fatalf("FindExistingOutput stale config: %v", err)
	}
	if resStale.Kind != "none" {
		t.Fatalf("expected kind=none when config.toml is newer than manifest/outputs, got %+v", resStale)
	}
}
