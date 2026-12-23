package server

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func TestSortedVCFEstimateInputPrecedence(t *testing.T) {
	root := evalTestDir(t)
	folder := filepath.Join(root, "Alice")
	if err := os.Mkdir(folder, 0o755); err != nil {
		t.Fatal(err)
	}
	source := filepath.Join(folder, "calls.vcf")
	copyPath := filepath.Join(folder, "calls_sorted.vcf.gz")
	vcf := []byte("##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t2\t.\tA\tG\t.\tPASS\t.\n")
	packed := buildServerTestBGZF(t, vcf)
	for path, data := range map[string][]byte{source: vcf, copyPath: packed} {
		if err := os.WriteFile(path, data, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(copyPath+".tbi", []byte("idx"), 0o600); err != nil {
		t.Fatal(err)
	}
	fileRecord := func(path string, data []byte) map[string]any {
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		return map[string]any{
			"path": path, "canonical_path": path, "exists": true,
			"fingerprint": testWGSEFP1(t, data), "size_bytes": info.Size(),
			"mtime": info.ModTime().UTC().Format(time.RFC3339Nano),
		}
	}
	result := map[string]any{
		"schema": "wgsextract.result/1", "command": "vcf sort", "status": "ok", "exit_code": 0,
		"inputs": []any{fileRecord(source, vcf)}, "outputs": []any{fileRecord(copyPath, packed)},
	}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: realServerTempDir(t), Allowed: []string{root},
		ServerActivityDir: filepath.Join(realServerTempDir(t), "activity"),
		Spawner:           &staticResultSpawner{buildResult: func(jobs.WorkerLaunchSpec) map[string]any { return result }},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	sub, err := mgr.Submit(jobs.SubmitRequest{Op: "vcf/sort", Kind: jobs.KindJob, Params: map[string]any{"input": source}})
	if err != nil {
		t.Fatal(err)
	}
	finished, err := mgr.Wait(t.Context(), sub.ID(), 5*time.Second)
	if err != nil || finished.Status() != jobs.StatusSucceeded {
		t.Fatalf("sort failed: %v, %v", finished, err)
	}
	pf := &stubPreflightEvaluator{}
	svc := library.NewService(library.Options{AllowedRoots: []string{root}, RegistryPath: filepath.Join(realServerTempDir(t), "library.json")})
	_, client, base, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary: svc, NativeJobManager: mgr, PreflightEvaluator: pf, PreflightAllowed: []string{root},
	})
	for _, tc := range []struct {
		name    string
		params  map[string]any
		covered bool
	}{
		{"input", map[string]any{"input": source}, true},
		{"vcf_input", map[string]any{"vcf_input": source}, true},
		{"override", map[string]any{"input": copyPath, "vcf_input": source}, true},
		{"empty override", map[string]any{"input": source, "vcf_input": ""}, true},
		{"uncovered override", map[string]any{"input": source, "vcf_input": copyPath}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			response, raw := doJSONString(t, client, http.MethodPost, base+"/v1/estimate", map[string]any{
				"op": "vcf/index", "params": tc.params,
			}, map[string]string{auth.APITokenHeader: testDesktopToken})
			if response.StatusCode != http.StatusOK {
				t.Fatalf("estimate: %d %s", response.StatusCode, raw)
			}
			pf.mu.Lock()
			stamps := pf.lastEstimate.Context.SortedVCFStamps
			pf.mu.Unlock()
			if tc.covered {
				if len(stamps) != 3 || stamps[source][2].String() != fmt.Sprint(len(vcf)) || stamps[copyPath][2].String() != fmt.Sprint(len(packed)) {
					t.Fatalf("missing sorted-copy decision: %v", stamps)
				}
			} else if len(stamps) != 0 {
				t.Fatalf("decision used overridden input: %v", stamps)
			}
		})
	}
}
