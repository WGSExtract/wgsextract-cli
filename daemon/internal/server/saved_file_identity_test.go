package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

// The daemon pins each saved file and Python opens it, so both must name the
// file the same way. On ReFS their Windows file IDs differ in width (#2995).
func TestSavedResultsOpenThroughRealPythonLookup(t *testing.T) {
	t.Parallel()

	pythonBin := os.Getenv("WGSE_PYTHON")
	if pythonBin == "" {
		if found, err := testruntime.Python(t, "python3", "python"); err == nil {
			pythonBin = found
		}
	}
	if pythonBin == "" {
		t.Skip("python interpreter unavailable")
	}
	src, err := filepath.Abs(filepath.Join("..", "..", "..", "src"))
	if err != nil {
		t.Fatal(err)
	}

	base := realServerTempDir(t)
	allowedDir := filepath.Join(base, "allowed")
	jobsDir := filepath.Join(base, "jobs")
	for _, dir := range []string{allowedDir, jobsDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	record := func(name, role, kind, content string) map[string]any {
		t.Helper()
		path := filepath.Join(allowedDir, name)
		if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		return map[string]any{
			"path": path, "canonical_path": path, "role": role, "kind": kind, "exists": true,
			"size_bytes": info.Size(), "mtime": info.ModTime().UTC().Format(time.RFC3339Nano),
			"fingerprint": testWGSEFP1(t, []byte(content)),
		}
	}
	writeJob := func(id, op string, params, result map[string]any) {
		t.Helper()
		writeSavedJob(t, jobsDir, id, op, params, result)
	}

	const (
		reportJob   = "aaaaaaaa-2995-4222-8333-444444444444"
		variantsJob = "bbbbbbbb-2995-4222-8333-444444444444"
		coverageJob = "cccccccc-2995-4222-8333-444444444444"
	)
	report := record("sample_personal_report.json", "report_json", "json",
		`{"schema":"wgsextract.report/1","generated":"2026-01-01T00:00:00Z","sample":"Synthetic","sections":{}}`)
	writeJob(reportJob, "report/make", map[string]any{}, map[string]any{"outputs": []any{report}})
	variants := record("sample_variants.tsv", "variant_table", "tsv", "chrom\tpos\tgene\nchr1\t100\tBRCA1\n")
	writeJob(variantsJob, "vcf/export", map[string]any{}, map[string]any{"outputs": []any{variants}})
	bam := record("sample.bam", "input", "bam", "synthetic alignment bytes")
	writeJob(coverageJob, "qc/coverage", map[string]any{"input": bam["path"], "bins": true}, map[string]any{
		"inputs": []any{bam},
		"outputs": []any{record("sample_bins.tsv", "coverage_bins", "tsv",
			"Seq Name\tModel Len\tModel N Len\tDepth 0 fraction\tDepth 1-3 fraction\tDepth 4-7 fraction\tDepth 8+ fraction\n"+
				"chr1\t1000\t100\t0.1\t0.2\t0.3\t0.4\n")},
		"metrics": map[string]any{"ard_mapped": 28.5, "reads_mapped_pct": 99.2},
		"details": map[string]any{"chromosomes": []any{}},
	})

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: jobsDir, Allowed: []string{allowedDir}}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	evaluator := &jobs.PythonPreflightEvaluator{
		Executable: pythonBin,
		Env:        append(os.Environ(), "PYTHONPATH="+src),
		Timeout:    60 * time.Second,
	}
	defer evaluator.Close()
	_, client, desktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeJobManager:   mgr,
		PreflightEvaluator: evaluator,
		PreflightAllowed:   []string{allowedDir},
	})
	get := func(job, view string) (int, string) {
		t.Helper()
		resp, body := doJSONString(t, client, http.MethodGet, desktopBase+"/v1/jobs/"+job+"/"+view, nil,
			map[string]string{auth.APITokenHeader: testDesktopToken})
		return resp.StatusCode, body
	}

	for _, tc := range []struct{ job, view, want string }{
		{reportJob, "report", "Synthetic"},
		{variantsJob, "variants", "BRCA1"},
		{coverageJob, "coverage", `"fractions"`},
	} {
		if status, body := get(tc.job, tc.view); status != http.StatusOK || !strings.Contains(body, tc.want) {
			t.Errorf("unchanged saved %s did not open: %d %s", tc.view, status, body)
		}
	}

	// A replacement may have the recorded length and time; only its content tells.
	for _, tc := range []struct {
		job, view, was, now string
		file                map[string]any
	}{
		{reportJob, "report", "Synthetic", "Different", report},
		{variantsJob, "variants", "BRCA1", "BRCA2", variants},
	} {
		for name, replace := range map[string]func(*testing.T, string, []byte){"renamed": renameOver, "rewritten": rewriteInPlace} {
			path := tc.file["path"].(string)
			original := swapContent(t, path, tc.was, tc.now, replace)
			if status, body := get(tc.job, tc.view); status != http.StatusConflict || !strings.Contains(body, "file_changed") {
				t.Errorf("%s replacement of the saved %s = %d %s, want 409 file_changed", name, tc.view, status, body)
			}
			restoreContent(t, path, original, replace)
			if status, body := get(tc.job, tc.view); status != http.StatusOK || !strings.Contains(body, tc.was) {
				t.Errorf("restored %s = %d %s, want it to open", tc.view, status, body)
			}
		}
	}

	// A real edit after the job finished must still be refused.
	path := report["path"].(string)
	later := time.Now().Add(time.Hour)
	if err := os.Chtimes(path, later, later); err != nil {
		t.Fatal(err)
	}
	if status, body := get(reportJob, "report"); status != http.StatusConflict || !strings.Contains(body, "file_changed") {
		t.Errorf("edited report = %d %s, want 409 file_changed", status, body)
	}
}

func TestPythonArtifactIdentityIsExactOrAbsent(t *testing.T) {
	for _, tc := range []struct {
		meta confined.FileMeta
		want string
	}{
		{confined.FileMeta{Dev: 14007595053694415887, Ino: 6917529058041800944, Ino128: "34628818270977928999206914", Size: 7, MtimeNs: 9},
			`{"dev":14007595053694415887,"ino":34628818270977928999206914,"size":7,"mtime_ns":9}`},
		{confined.FileMeta{Dev: 1, Ino: 9223372036854775809, Size: 7, MtimeNs: 9}, `{"dev":1,"ino":9223372036854775809,"size":7,"mtime_ns":9}`},
		{confined.FileMeta{Dev: 1, Ino: 42, Ino128Unavailable: true, Size: 7, MtimeNs: 9}, `null`},
	} {
		raw, err := json.Marshal(metaToIdentity(tc.meta).pythonArtifactIdentity())
		if err != nil {
			t.Fatal(err)
		}
		if string(raw) != tc.want {
			t.Errorf("pin = %s, want %s", raw, tc.want)
		}
	}

	first := metaToIdentity(confined.FileMeta{Dev: 1, Ino: 7, Ino128: "18446744073709551623", IsRegular: true})
	second := first
	second.Ino128 = "36893488147419103239"
	if !fileIdentityEqual(first, first) || fileIdentityEqual(first, second) {
		t.Error("two ReFS files sharing a 64-bit index must differ")
	}
}

func TestBrowserSaveWithoutHardLinks(t *testing.T) {
	t.Parallel()
	for _, scenario := range []string{"success", "concurrent creation", "cancelled copy"} {
		t.Run(scenario, func(t *testing.T) {
			folder, err := confined.CanonicalRoot(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			dst := filepath.Join(folder, "result.txt")
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			unsupported := func(string, string) error {
				switch scenario {
				case "concurrent creation":
					if err := os.WriteFile(dst, []byte("other"), 0o600); err != nil {
						t.Fatal(err)
					}
				case "cancelled copy":
					cancel()
				}
				return syscall.EPERM
			}
			herr := saveArtifactStreamWithLink(ctx, dst, strings.NewReader("result"), true, unsupported)
			files, err := os.ReadDir(folder)
			if err != nil {
				t.Fatal(err)
			}
			want := "result"
			switch scenario {
			case "concurrent creation":
				if herr == nil || herr.Status != http.StatusConflict || herr.Code != "save_destination_exists" {
					t.Fatalf("expected destination conflict, got %v", herr)
				}
				want = "other"
			case "cancelled copy":
				if herr == nil || herr.Status != http.StatusRequestTimeout || len(files) != 0 {
					t.Fatalf("cancelled save: error=%v files=%v", herr, files)
				}
				return
			default:
				if herr != nil {
					t.Fatalf("save without hard links failed: %v", herr)
				}
			}
			if data, err := os.ReadFile(dst); err != nil || string(data) != want || len(files) != 1 {
				t.Fatalf("destination = %q, want %q, err=%v files=%v", data, want, err, files)
			}
		})
	}
}

type failingSaveReader func()

func (fail failingSaveReader) Read([]byte) (int, error) {
	fail()
	return 0, io.ErrUnexpectedEOF
}

func TestFailedBrowserCopyOnlyRemovesItsOwnFile(t *testing.T) {
	t.Parallel()
	for _, scenario := range []string{"partial", "replacement"} {
		t.Run(scenario, func(t *testing.T) {
			if scenario == "replacement" && runtime.GOOS == "windows" {
				t.Skip("an open Windows output denies deletion")
			}
			folder, err := confined.CanonicalRoot(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			dir, err := confined.OpenDirNoFollow(folder)
			if err != nil {
				t.Fatal(err)
			}
			defer dir.Close()
			dst := filepath.Join(folder, "result.txt")
			src := io.MultiReader(strings.NewReader("part"), failingSaveReader(func() {
				if got, err := os.ReadFile(dst); err != nil || string(got) != "part" {
					t.Fatalf("expected partial data before failure: %q, %v", got, err)
				}
				if scenario == "replacement" {
					if err := os.Remove(dst); err != nil {
						t.Fatal(err)
					}
					if err := os.WriteFile(dst, []byte("replacement"), 0o600); err != nil {
						t.Fatal(err)
					}
				}
			}))
			if err := copyExclusiveBrowserFile(dir, filepath.Base(dst), src, 10); !errors.Is(err, io.ErrUnexpectedEOF) {
				t.Fatalf("expected a failed copy, got %v", err)
			}
			if scenario == "replacement" {
				if got, err := os.ReadFile(dst); err != nil || string(got) != "replacement" {
					t.Fatalf("cleanup changed the replacement: %q, %v", got, err)
				}
			} else if _, err := os.Stat(dst); !os.IsNotExist(err) {
				t.Fatalf("failed copy left a partial file: %v", err)
			}
		})
	}
}

// The browser save checks this before it writes to, publishes or removes the file.
func TestSavedPartialNeedsTheCompleteFileID(t *testing.T) {
	created := confined.FileMeta{Dev: 1, Ino: 7, Ino128: "18446744073709551623", IsRegular: true}
	other, unreadable, link := created, created, created
	other.Ino128 = "36893488147419103239"
	unreadable.Ino128, unreadable.Ino128Unavailable = "", true
	link.IsRegular = false
	partial := metaToIdentity(created)
	if !isSavedPartial(created, partial) {
		t.Error("the save's own file was refused")
	}
	for name, meta := range map[string]confined.FileMeta{
		"a file sharing the 64-bit index": other, "a file whose ID can't be read": unreadable, "a link": link,
	} {
		if isSavedPartial(meta, partial) {
			t.Errorf("%s was taken for the save's own file", name)
		}
	}
}

func TestETagsNameTheCompleteFileID(t *testing.T) {
	first := FileIdentity{Dev: 1, Ino: 7, Ino128: "18446744073709551623", Size: 3, MtimeNs: 4, CtimeNs: 5}
	second := first
	second.Ino128 = "36893488147419103239"
	if fileIdentityHexETag(first) == fileIdentityHexETag(second) || fileIdentityBase64ETag(first) == fileIdentityBase64ETag(second) {
		t.Error("two ReFS files sharing a 64-bit index have one ETag")
	}
}

func writeSavedJob(t *testing.T, jobsDir, id, op string, params, result map[string]any) {
	t.Helper()
	result["schema"], result["command"], result["status"], result["exit_code"] = "wgsextract.result/1", op, "ok", 0
	raw, err := json.Marshal(map[string]any{
		"schema": jobs.RecordSchema, "id": id, "op": op, "kind": "job", "params": params,
		"status": "succeeded", "created": "2026-04-12T00:00:00+00:00", "finished": "2026-04-12T00:00:01+00:00",
		"result": result,
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(jobsDir, id+".json"), raw, 0o600); err != nil {
		t.Fatal(err)
	}
}

func renameOver(t *testing.T, path string, content []byte) {
	t.Helper()
	if err := os.WriteFile(path+".new", content, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(path+".new", path); err != nil {
		t.Fatal(err)
	}
}

func rewriteInPlace(t *testing.T, path string, content []byte) {
	t.Helper()
	f, err := os.OpenFile(path, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := f.Close(); err != nil {
			t.Error(err)
		}
	}()
	if _, err := f.Write(content); err != nil {
		t.Fatal(err)
	}
}

// swapContent replaces was by now, which has the same length, and puts the old
// time back. It returns the original content.
func swapContent(t *testing.T, path, was, now string, replace func(*testing.T, string, []byte)) []byte {
	t.Helper()
	original, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	restoreContent(t, path, []byte(strings.Replace(string(original), was, now, 1)), replace)
	return original
}

func restoreContent(t *testing.T, path string, content []byte, replace func(*testing.T, string, []byte)) {
	t.Helper()
	info, err := os.Stat(path)
	if err != nil || info.Size() != int64(len(content)) {
		t.Fatalf("%s: %v, or the replacement has another length", path, err)
	}
	replace(t, path, content)
	if err := os.Chtimes(path, info.ModTime(), info.ModTime()); err != nil {
		t.Fatal(err)
	}
}

// The other routes that show or hand out a saved file check its content too.
// Records from before fingerprints have only the length and time to go by.
func TestSavedFileRoutesCheckTheRecordedContent(t *testing.T) {
	base := realServerTempDir(t)
	allowedDir, jobsDir := filepath.Join(base, "allowed"), filepath.Join(base, "jobs")
	for _, dir := range []string{allowedDir, jobsDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	const content = "#sample_a\tsample_b\trelatedness\nA\tB\t0.50\n"
	table := filepath.Join(allowedDir, "pairs.tsv")
	if err := os.WriteFile(table, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(table)
	if err != nil {
		t.Fatal(err)
	}
	ids := map[string]string{
		testWGSEFP1(t, []byte(content)): "dddddddd-2995-4222-8333-444444444444",
		"":                              "eeeeeeee-2995-4222-8333-444444444444",
	}
	for fingerprint, id := range ids {
		output := map[string]any{
			"path": table, "canonical_path": table, "role": "relate_pairs", "kind": "tsv", "exists": true,
			"size_bytes": info.Size(), "mtime": info.ModTime().UTC().Format(time.RFC3339Nano),
		}
		if fingerprint != "" {
			output["fingerprint"] = fingerprint
		}
		writeSavedJob(t, jobsDir, id, "ancestry/relate", map[string]any{}, map[string]any{"outputs": []any{output}})
	}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: jobsDir, Allowed: []string{allowedDir}}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	_, client, desktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{NativeJobManager: mgr, PreflightAllowed: []string{allowedDir}})
	get := func(path string) (int, string) {
		t.Helper()
		resp, body := doJSONString(t, client, http.MethodGet, desktopBase+path, nil, map[string]string{auth.APITokenHeader: testDesktopToken})
		return resp.StatusCode, body
	}
	check := func(name, id string, shown bool, value string) {
		t.Helper()
		_, listing := get("/api/next/jobs/" + id + "/outputs")
		var outputs struct {
			Files []struct {
				Receipt string `json:"receipt"`
			} `json:"files"`
		}
		if err := json.Unmarshal([]byte(listing), &outputs); err != nil || len(outputs.Files) != 1 {
			t.Fatalf("outputs = %s (%v)", listing, err)
		}
		for _, path := range []string{
			"/api/next/jobs/" + id + "/relatedness",
			"/api/next/files/jobs/" + id + "/" + outputs.Files[0].Receipt + "/download",
		} {
			if status, body := get(path); strings.Contains(body, value) != shown {
				t.Errorf("%s: %s = %d %s, content shown should be %v", name, path, status, body, shown)
			}
		}
	}
	recorded, legacy := ids[testWGSEFP1(t, []byte(content))], ids[""]
	check("unchanged", recorded, true, "0.50")
	check("unchanged, no fingerprint", legacy, true, "0.50")
	swapContent(t, table, "0.50", "0.25", rewriteInPlace)
	check("replaced", recorded, false, "0.25")
	check("replaced, no fingerprint", legacy, true, "0.25")
}

// The content check and Python's read are separate, so an edit may fall between.
func TestSavedReportEditedWhilePythonReadsItIsRefused(t *testing.T) {
	base := realServerTempDir(t)
	allowedDir, jobsDir := filepath.Join(base, "allowed"), filepath.Join(base, "jobs")
	for _, dir := range []string{allowedDir, jobsDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	const id, content = "ffffffff-2995-4222-8333-444444444444", `{"sample":"Synthetic"}`
	report := filepath.Join(allowedDir, "a_personal_report.json")
	if err := os.WriteFile(report, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(report)
	if err != nil {
		t.Fatal(err)
	}
	writeSavedJob(t, jobsDir, id, "report/make", map[string]any{}, map[string]any{"outputs": []any{map[string]any{
		"path": report, "canonical_path": report, "role": "report_json", "kind": "json", "exists": true,
		"size_bytes": info.Size(), "mtime": info.ModTime().UTC().Format(time.RFC3339Nano),
		"fingerprint": testWGSEFP1(t, []byte(content)),
	}}})
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: jobsDir, Allowed: []string{allowedDir}}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	evaluator := &lookupCapturePreflight{
		runLookupFn: func(context.Context, string, map[string]any, jobs.PreflightContext) (jobs.LookupResult, error) {
			swapContent(t, report, "Synthetic", "Different", rewriteInPlace)
			return jobs.LookupDocument{"sample": "Different"}, nil
		},
	}
	_, client, desktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeJobManager: mgr, PreflightEvaluator: evaluator, PreflightAllowed: []string{allowedDir},
	})
	resp, body := doJSONString(t, client, http.MethodGet, desktopBase+"/v1/jobs/"+id+"/report", nil,
		map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusConflict || !strings.Contains(body, "file_changed") {
		t.Errorf("report edited while it was read = %d %s, want 409 file_changed", resp.StatusCode, body)
	}
}
