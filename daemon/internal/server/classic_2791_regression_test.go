package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func Test2791LocalizeControlOptionsIncludesTooltip(t *testing.T) {
	raw := map[string]any{
		"pages": []any{
			map[string]any{
				"id": "info-bam",
				"sections": []any{
					map[string]any{
						"id": "haplogroup-analysis",
						"controls": []any{
							map[string]any{
								"id":    "yleaf_tree",
								"label": "controls.ancestry.ancestry-inputs.yleaf_tree.label",
								"options": []any{
									map[string]any{
										"id":      "ftdna",
										"title":   "options.ancestry.ancestry-inputs.yleaf_tree.ftdna.title",
										"tooltip": "options.ancestry.ancestry-inputs.yleaf_tree.ftdna.tooltip",
									},
								},
								"settings": []any{
									map[string]any{
										"id": "nested_setting",
										"options": []any{
											map[string]any{
												"id":      "mitotree-rcrs",
												"title":   "options.cli.value.mitotree-rcrs.title",
												"tooltip": "options.cli.value.mitotree-rcrs.tooltip",
											},
										},
									},
								},
							},
						},
					},
				},
			},
		},
	}
	table := map[string]string{
		"options.ancestry.ancestry-inputs.yleaf_tree.ftdna.title":   "FamilyTreeDNA",
		"options.ancestry.ancestry-inputs.yleaf_tree.ftdna.tooltip": "FamilyTreeDNA Y-DNA Haplotree — non-commercial use only.",
		"options.cli.value.mitotree-rcrs.title":                     "FamilyTreeDNA Mitotree",
		"options.cli.value.mitotree-rcrs.tooltip":                   "FamilyTreeDNA mtDNA tree — non-commercial use only.",
	}

	got := localizeManifestRaw(raw, table)
	pages := got["pages"].([]any)
	sections := pages[0].(map[string]any)["sections"].([]any)
	ctrls := sections[0].(map[string]any)["controls"].([]any)
	ctrl := ctrls[0].(map[string]any)

	opt := ctrl["options"].([]any)[0].(map[string]any)
	if opt["tooltip"] != table["options.ancestry.ancestry-inputs.yleaf_tree.ftdna.tooltip"] {
		t.Fatalf("expected localized control option tooltip, got %q", opt["tooltip"])
	}

	setting := ctrl["settings"].([]any)[0].(map[string]any)
	sopt := setting["options"].([]any)[0].(map[string]any)
	if sopt["tooltip"] != table["options.cli.value.mitotree-rcrs.tooltip"] {
		t.Fatalf("expected localized setting option tooltip, got %q", sopt["tooltip"])
	}
}

func new2791BundleTestServer(t *testing.T, manifest map[string]any) (*Server, string, string) {
	t.Helper()
	tmp := t.TempDir()
	bundleDir := filepath.Join(tmp, "bundle")
	if err := os.MkdirAll(bundleDir, 0o755); err != nil {
		t.Fatal(err)
	}
	rawM, err := json.Marshal(manifest)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), rawM, 0o600); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{
		APIToken:      testDesktopToken,
		BundleRoot:    bundleDir,
		WorkspaceDir:  tmp,
		AppSupportDir: filepath.Join(tmp, "support"),
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	ts, _ := startDesktopTestServer(t, srv)
	return srv, bundleDir, ts.URL
}

func Test2791ManifestNormalizesLegacyJobHistory(t *testing.T) {
	_, bundleDir, baseURL := new2791BundleTestServer(t, map[string]any{
		"bundleID":    "test-bundle",
		"displayName": "Test Bundle",
		"pages":       []any{},
	})

	statePath := filepath.Join(bundleDir, "state.json")
	legacyState := map[string]any{
		"jobHistory": []any{
			map[string]any{
				"id":         "legacy-ok",
				"actionID":   "basic-info",
				"title":      "Basic info",
				"status":     "succeeded",
				"startedAt":  "2026-12-17T06:39:28.402Z",
				"finishedAt": "2026-12-17T06:39:29.156Z",
			},
			map[string]any{
				"id":         "legacy-fail",
				"actionID":   "calculate-coverage",
				"title":      "Calculate coverage",
				"status":     "failed",
				"startedAt":  "2026-12-17T06:40:21.894Z",
				"finishedAt": "2026-12-17T06:43:16.959Z",
			},
		},
	}
	raw, err := json.Marshal(legacyState)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(statePath, raw, 0o600); err != nil {
		t.Fatal(err)
	}

	req, err := http.NewRequest(http.MethodGet, baseURL+"/api/manifest", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("X-GFC-Token", testDesktopToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/manifest status=%d", resp.StatusCode)
	}
	var payload map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		t.Fatal(err)
	}
	bs := payload["bundleState"].(map[string]any)
	hist := bs["jobHistory"].([]any)
	if len(hist) != 2 {
		t.Fatalf("expected 2 jobHistory entries, got %d", len(hist))
	}

	first := hist[0].(map[string]any)
	if first["kind"] != "success" {
		t.Fatalf("expected first kind=success, got %v", first["kind"])
	}
	if _, ok := first["startedAt"].(float64); !ok {
		t.Fatalf("expected numeric epoch-ms startedAt, got %T (%v)", first["startedAt"], first["startedAt"])
	}
	if _, ok := first["finishedAt"].(float64); !ok {
		t.Fatalf("expected numeric epoch-ms finishedAt, got %T (%v)", first["finishedAt"], first["finishedAt"])
	}
	if _, ok := first["warningCount"].(float64); !ok {
		t.Fatalf("expected numeric warningCount, got %T (%v)", first["warningCount"], first["warningCount"])
	}

	second := hist[1].(map[string]any)
	if second["kind"] != "error" {
		t.Fatalf("expected second kind=error, got %v", second["kind"])
	}
}

func Test2791RunStreamPersistsClassicJobSummarySchema(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell action test")
	}
	_, bundleDir, baseURL := new2791BundleTestServer(t, map[string]any{
		"bundleID":    "test-bundle",
		"displayName": "Test Bundle",
		"pages": []any{
			map[string]any{
				"id": "p1",
				"sections": []any{
					map[string]any{
						"id": "s1",
						"controls": []any{
							map[string]any{
								"id":       "bam_path",
								"kind":     "path",
								"pathType": "file",
							},
						},
						"actions": []any{
							map[string]any{
								"id":           "run-echo",
								"title":        "Echo Test",
								"primaryInput": "bam_path",
								"command": map[string]any{
									"executable": "/bin/sh",
									"arguments":  []any{"-c", "echo ok"},
								},
							},
						},
					},
				},
			},
		},
	})

	bodyBytes, _ := json.Marshal(map[string]any{
		"action": map[string]any{"pageID": "p1", "sectionID": "s1", "actionID": "run-echo"},
		"context": map[string]any{
			"fieldValues": map[string]any{"bam_path": "/tmp/sample.cram"},
		},
	})
	req, err := http.NewRequest(http.MethodPost, baseURL+"/api/run/stream", bytes.NewReader(bodyBytes))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-GFC-Token", testDesktopToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/run/stream status=%d", resp.StatusCode)
	}
	// Drain stream until complete.
	var sink bytes.Buffer
	_, _ = sink.ReadFrom(resp.Body)

	stateRaw, err := os.ReadFile(filepath.Join(bundleDir, "state.json"))
	if err != nil {
		t.Fatalf("expected state.json: %v", err)
	}
	var st map[string]any
	if err := json.Unmarshal(stateRaw, &st); err != nil {
		t.Fatal(err)
	}
	hist, _ := st["jobHistory"].([]any)
	if len(hist) != 1 {
		t.Fatalf("expected 1 jobHistory entry, got %d: %s", len(hist), stateRaw)
	}
	entry := hist[0].(map[string]any)
	if entry["kind"] != "success" {
		t.Fatalf("expected kind=success, got %v (entry=%+v)", entry["kind"], entry)
	}
	if _, ok := entry["startedAt"].(float64); !ok {
		t.Fatalf("expected numeric epoch-ms startedAt, got %T (%v)", entry["startedAt"], entry["startedAt"])
	}
	if _, ok := entry["finishedAt"].(float64); !ok {
		t.Fatalf("expected numeric epoch-ms finishedAt, got %T (%v)", entry["finishedAt"], entry["finishedAt"])
	}
	if wc, ok := entry["warningCount"].(float64); !ok || wc != 0 {
		t.Fatalf("expected warningCount=0, got %T (%v)", entry["warningCount"], entry["warningCount"])
	}
	if entry["primaryFile"] != "/tmp/sample.cram" {
		t.Fatalf("expected primaryFile=/tmp/sample.cram, got %v", entry["primaryFile"])
	}
}

func Test2791PrimaryInputContextExprAndWarningExitSeverity(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell action test")
	}
	_, bundleDir, baseURL := new2791BundleTestServer(t, map[string]any{
		"bundleID":    "test-bundle",
		"displayName": "Test Bundle",
		"pages": []any{
			map[string]any{
				"id": "p1",
				"sections": []any{
					map[string]any{
						"id": "s1",
						"actions": []any{
							map[string]any{
								"id":           "run-warn-exit",
								"title":        "Warn Exit",
								"primaryInput": "row.ref",
								"command": map[string]any{
									"executable": "/bin/sh",
									"arguments":  []any{"-c", "exit 130"},
								},
							},
						},
					},
				},
			},
		},
	})

	bodyBytes, _ := json.Marshal(map[string]any{
		"action": map[string]any{"pageID": "p1", "sectionID": "s1", "actionID": "run-warn-exit"},
		"context": map[string]any{
			"rowValues": map[string]any{"ref": "/tmp/row-genome.fa.gz"},
		},
	})
	req, err := http.NewRequest(http.MethodPost, baseURL+"/api/run/stream", bytes.NewReader(bodyBytes))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-GFC-Token", testDesktopToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/run/stream status=%d", resp.StatusCode)
	}
	var sink bytes.Buffer
	_, _ = sink.ReadFrom(resp.Body)

	stateRaw, err := os.ReadFile(filepath.Join(bundleDir, "state.json"))
	if err != nil {
		t.Fatalf("expected state.json: %v", err)
	}
	var st map[string]any
	if err := json.Unmarshal(stateRaw, &st); err != nil {
		t.Fatal(err)
	}
	hist, _ := st["jobHistory"].([]any)
	if len(hist) != 1 {
		t.Fatalf("expected 1 jobHistory entry, got %d: %s", len(hist), stateRaw)
	}
	entry := hist[0].(map[string]any)
	if entry["kind"] != "warning" {
		t.Fatalf("expected exit 130 kind=warning, got %v (entry=%+v)", entry["kind"], entry)
	}
	if entry["primaryFile"] != "/tmp/row-genome.fa.gz" {
		t.Fatalf("expected primaryFile=/tmp/row-genome.fa.gz from row.ref, got %v", entry["primaryFile"])
	}
}
