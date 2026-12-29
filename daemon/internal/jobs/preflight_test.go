package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

func TestComputeOnlineOnlyDigestMatchesPythonGoldenVectors(t *testing.T) {
	// Golden digests generated directly by src/wgsextract_cli/server/online_only_approval.py:
	//   online_only_digest(files, unconfirmed_references)
	cases := []struct {
		name string
		keys []string
		want string
	}{
		{
			name: "single",
			keys: []string{"/data/sample.bam"},
			want: "ace565d8aa6ee5911617a76c94a8ace929a324ad9c6123190e0ea3a98d7a36db",
		},
		{
			name: "multi_sorted_dedup_with_unconfirmed_ref",
			keys: []string{
				"/data/b.bam",
				"/data/a.bam",
				"/data/a.bam",
				UnconfirmedReferencePrefix + "/refs/lib",
			},
			want: "e1b8137d485edb2806ab33b7e99ca2c7ce4af6b3ee35c09d5721dc3e535d30b9",
		},
		{
			name: "unicode_bmp_and_surrogate_pair",
			keys: []string{"/data/caf\u00e9_\U0001f9ec.bam"},
			want: "583eeb25546fd34020a5cfca1479e907f0035b12a0bd6f4281fe6f8b8e25276e",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := ComputeOnlineOnlyDigest(tc.keys)
			if got != tc.want {
				t.Fatalf("ComputeOnlineOnlyDigest(%q) = %s, want %s", tc.keys, got, tc.want)
			}
		})
	}
}

func TestPreflightContextAllowedJSONPreservation(t *testing.T) {
	cases := []struct {
		name     string
		allowed  []string
		wantFrag string
	}{
		{name: "nil_unrestricted", allowed: nil, wantFrag: `"allowed":null`},
		{name: "empty_deny_all", allowed: []string{}, wantFrag: `"allowed":[]`},
		{name: "populated", allowed: []string{"/safe/dir"}, wantFrag: `"allowed":["/safe/dir"]`},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			pctx := PreflightContext{Allowed: tc.allowed}
			cloned := pctx.Clone()
			raw, err := json.Marshal(cloned)
			if err != nil {
				t.Fatalf("marshal PreflightContext: %v", err)
			}
			if !strings.Contains(string(raw), tc.wantFrag) {
				t.Fatalf("JSON %s missing %s", raw, tc.wantFrag)
			}
		})
	}
}

func TestValidateSubmissionAdmissionOptionBPathAndWritability(t *testing.T) {
	base := t.TempDir()
	allowedDir := filepath.Join(base, "allowed")
	outsideDir := filepath.Join(base, "outside")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatalf("mkdir allowed: %v", err)
	}
	if err := os.MkdirAll(outsideDir, 0o755); err != nil {
		t.Fatalf("mkdir outside: %v", err)
	}
	inFile := filepath.Join(allowedDir, "sample.bam")
	if err := os.WriteFile(inFile, []byte("bam"), 0o600); err != nil {
		t.Fatalf("write input: %v", err)
	}

	// 1. Non-nil empty Allowed: []string{} MUST fail closed with 403 path_not_allowed.
	_, err := ValidateSubmissionAdmission(&PreparedSubmission{
		Op:           "qc/coverage",
		Kind:         KindJob,
		Params:       map[string]any{"input": inFile, "outdir": allowedDir},
		Outdir:       allowedDir,
		WriteFolders: []string{allowedDir},
	}, PreflightContext{Allowed: []string{}}, false, "")
	assertRequestError(t, err, http.StatusForbidden, "path_not_allowed")

	// 2. Input or output outside Allowed -> 403 path_not_allowed.
	_, err = ValidateSubmissionAdmission(&PreparedSubmission{
		Op:           "qc/coverage",
		Kind:         KindJob,
		Params:       map[string]any{"input": filepath.Join(outsideDir, "other.bam"), "outdir": allowedDir},
		Outdir:       allowedDir,
		WriteFolders: []string{allowedDir},
	}, PreflightContext{Allowed: []string{allowedDir}}, false, "")
	assertRequestError(t, err, http.StatusForbidden, "path_not_allowed")

	_, err = ValidateSubmissionAdmission(&PreparedSubmission{
		Op:           "qc/coverage",
		Kind:         KindJob,
		Params:       map[string]any{"input": inFile, "outdir": outsideDir},
		Outdir:       outsideDir,
		WriteFolders: []string{outsideDir},
	}, PreflightContext{Allowed: []string{allowedDir}}, false, "")
	assertRequestError(t, err, http.StatusForbidden, "path_not_allowed")

	// 3. Relative path or parent traversal -> 400 usage.
	_, err = ValidateSubmissionAdmission(&PreparedSubmission{
		Op:     "qc/coverage",
		Kind:   KindQuery,
		Params: map[string]any{"input": "relative.bam"},
	}, PreflightContext{Allowed: []string{allowedDir}}, false, "")
	assertRequestError(t, err, http.StatusBadRequest, "usage")

	_, err = ValidateSubmissionAdmission(&PreparedSubmission{
		Op:     "qc/coverage",
		Kind:   KindQuery,
		Params: map[string]any{"input": allowedDir + string(os.PathSeparator) + ".." + string(os.PathSeparator) + "outside" + string(os.PathSeparator) + "x.bam"},
	}, PreflightContext{Allowed: []string{allowedDir}}, false, "")
	assertRequestError(t, err, http.StatusBadRequest, "usage")

	// 4. Option B (#2616): output path pointing to a regular file inside Allowed -> 403 output_not_writable.
	notADir := filepath.Join(allowedDir, "regular-file")
	if err := os.WriteFile(notADir, []byte("x"), 0o600); err != nil {
		t.Fatalf("write regular-file: %v", err)
	}
	_, err = ValidateSubmissionAdmission(&PreparedSubmission{
		Op:           "call/small",
		Kind:         KindJob,
		Params:       map[string]any{"input": inFile, "outdir": notADir},
		Outdir:       notADir,
		WriteFolders: []string{notADir},
	}, PreflightContext{Allowed: []string{allowedDir}}, false, "")
	assertRequestError(t, err, http.StatusForbidden, "output_not_writable")

	// 5. Option B (#2616): read-only output directory inside Allowed -> 403 output_not_writable (Unix).
	if runtime.GOOS != "windows" {
		roDir := filepath.Join(allowedDir, "readonly")
		if err := os.MkdirAll(roDir, 0o755); err != nil {
			t.Fatalf("mkdir roDir: %v", err)
		}
		if err := os.Chmod(roDir, 0o500); err != nil {
			t.Fatalf("chmod roDir: %v", err)
		}
		defer os.Chmod(roDir, 0o700)

		_, err = ValidateSubmissionAdmission(&PreparedSubmission{
			Op:           "call/small",
			Kind:         KindJob,
			Params:       map[string]any{"input": inFile, "outdir": roDir},
			Outdir:       roDir,
			WriteFolders: []string{roDir},
		}, PreflightContext{Allowed: []string{allowedDir}}, false, "")
		assertRequestError(t, err, http.StatusForbidden, "output_not_writable")

		// Symlink inside Allowed escaping to outsideDir -> 403 path_not_allowed.
		escLink := filepath.Join(allowedDir, "escape")
		if err := os.Symlink(outsideDir, escLink); err == nil {
			_, err = ValidateSubmissionAdmission(&PreparedSubmission{
				Op:           "call/small",
				Kind:         KindJob,
				Params:       map[string]any{"input": inFile, "outdir": escLink},
				Outdir:       escLink,
				WriteFolders: []string{escLink},
			}, PreflightContext{Allowed: []string{allowedDir}}, false, "")
			assertRequestError(t, err, http.StatusForbidden, "path_not_allowed")
		}
	}

	// 6. Valid writable output directory inside Allowed succeeds.
	validOut := filepath.Join(allowedDir, "out", "sub")
	approved, err := ValidateSubmissionAdmission(&PreparedSubmission{
		Op:           "call/small",
		Kind:         KindJob,
		Params:       map[string]any{"input": inFile, "outdir": validOut},
		Outdir:       validOut,
		WriteFolders: []string{validOut},
	}, PreflightContext{Allowed: []string{allowedDir}}, false, "")
	if err != nil {
		t.Fatalf("expected valid submission to pass, got: %v", err)
	}
	if len(approved) != 0 {
		t.Fatalf("expected no approved online-only keys, got %v", approved)
	}
}

func TestValidateSubmissionAdmissionOnlineOnly409DisclosureAndDigest(t *testing.T) {
	allowedDir := t.TempDir()
	inFile := filepath.Join(allowedDir, "cloud.bam")
	outDir := filepath.Join(allowedDir, "out")

	sub := &PreparedSubmission{
		Op:              "qc/coverage",
		Kind:            KindJob,
		Params:          map[string]any{"input": inFile, "outdir": outDir},
		Outdir:          outDir,
		WriteFolders:    []string{outDir},
		OnlineOnlyFiles: []string{"cloud.bam"},
		OnlineOnlyKeys:  []string{inFile},
	}
	pctx := PreflightContext{Allowed: []string{allowedDir}}
	wantDigest := ComputeOnlineOnlyDigest([]string{inFile})

	// 1. Without approval -> 409 file_online_only with disclosure and digest.
	_, err := ValidateSubmissionAdmission(sub, pctx, false, "")
	var reqErr *RequestError
	if !errors.As(err, &reqErr) || reqErr.Status != http.StatusConflict || reqErr.Code != "file_online_only" {
		t.Fatalf("expected 409 file_online_only, got %#v", err)
	}
	if reqErr.OnlineOnly == nil || reqErr.OnlineOnly.Digest != wantDigest {
		t.Fatalf("unexpected online_only disclosure: %+v, want digest %s", reqErr.OnlineOnly, wantDigest)
	}
	if len(reqErr.OnlineOnly.Files) != 1 || reqErr.OnlineOnly.Files[0] != "cloud.bam" {
		t.Fatalf("unexpected online_only files: %+v", reqErr.OnlineOnly.Files)
	}
	if reqErr.OnlineOnly.References == nil || len(reqErr.OnlineOnly.References) != 0 {
		t.Fatalf("expected non-nil empty references slice, got %#v", reqErr.OnlineOnly.References)
	}

	// 2. With allow_online_only=true but mismatched digest -> 409 with "changed" wording.
	_, err = ValidateSubmissionAdmission(sub, pctx, true, strings.Repeat("0", 64))
	if !errors.As(err, &reqErr) || reqErr.Status != http.StatusConflict || reqErr.Code != "file_online_only" {
		t.Fatalf("expected 409 on mismatched digest, got %#v", err)
	}
	if !strings.Contains(reqErr.Message, "changed since they were approved") {
		t.Fatalf("expected changed message, got %q", reqErr.Message)
	}

	// 3. With allow_online_only=true and exact digest -> approved keys returned!
	approved, err := ValidateSubmissionAdmission(sub, pctx, true, wantDigest)
	if err != nil {
		t.Fatalf("expected valid digest to succeed, got: %v", err)
	}
	if len(approved) != 1 || approved[0] != inFile {
		t.Fatalf("expected approved key [%s], got %v", inFile, approved)
	}

	// 4. Unconfirmed reference only -> 409 reference_unconfirmed.
	refSub := &PreparedSubmission{
		Op:                       "call/small",
		Kind:                     KindJob,
		Params:                   map[string]any{"outdir": outDir},
		Outdir:                   outDir,
		WriteFolders:             []string{outDir},
		UnconfirmedReferences:    []string{"genomes"},
		UnconfirmedReferenceKeys: []string{filepath.Join(allowedDir, "genomes")},
	}
	_, err = ValidateSubmissionAdmission(refSub, pctx, false, "")
	if !errors.As(err, &reqErr) || reqErr.Status != http.StatusConflict || reqErr.Code != "reference_unconfirmed" {
		t.Fatalf("expected 409 reference_unconfirmed, got %#v", err)
	}
	if reqErr.OnlineOnly == nil || reqErr.OnlineOnly.Files == nil || len(reqErr.OnlineOnly.Files) != 0 {
		t.Fatalf("expected non-nil empty files slice, got %+v", reqErr.OnlineOnly)
	}
	if len(reqErr.OnlineOnly.References) != 1 || reqErr.OnlineOnly.References[0] != "genomes" {
		t.Fatalf("unexpected references: %+v", reqErr.OnlineOnly.References)
	}
}

func TestPythonPreflightEvaluatorSubprocessProtocolAndEnvScrubbing(t *testing.T) {
	py, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found on PATH")
	}

	// Inline mock bridge script verifies stdin JSON ("allowed":[]), secret env scrubbing, and structured responses.
	mockScript := `import json, os, sys
req = json.loads(sys.stdin.read())
leaked = [k for k in os.environ if k.upper().startswith("GFC_")]
assert not leaked, f"GFC_* env leaked: {leaked!r}"
action = req["action"]
if action == "list_ops":
    allowed = req["context"]["allowed"]
    assert allowed == [] and isinstance(allowed, list), f"expected empty list, got {allowed!r}"
    print(json.dumps({"ok": True, "data": [{"op": "info/bam", "tool_name": "info_bam", "command": "info bam", "kind": "query", "summary": "Inspect BAM", "certification": "tested"}]}))
elif action == "prepare" and req["op"] == "bad/path":
    print(json.dumps({"ok": False, "error": {"status": 403, "code": "path_not_allowed", "message": "outside allowed"}}))
elif action == "estimate":
    print(json.dumps({"ok": True, "data": {"ready": True, "params": req["params"], "diagnostics": [],
        "working_copy_mode":"", "steps":[], "memory_bytes":None, "output_bytes":None, "temp_bytes":None,
        "download_bytes":None, "uncertainty":[], "disk":None, "threads":None, "wall_time_class":None, "unknown":[]}}))
elif action == "lookup" and req["name"] == "read_manifest":
    print(json.dumps({"ok": True, "data": {"schema": "wgsextract.result.v1", "status": "ok"}}))
else:
    print(json.dumps({"ok": False, "error": {"status": 404, "code": "unknown_op", "message": "not found"}}))
`

	t.Setenv("GFC_API_TOKEN", "secret-api-token-must-be-scrubbed")
	t.Setenv("GFC_UPSTREAM_TOKEN", "secret-upstream-token-must-be-scrubbed")
	t.Setenv("GFC_PORT_FILE", "/tmp/secret-port-file-must-be-scrubbed")

	eval := &PythonPreflightEvaluator{
		Executable: py,
		Args:       []string{"-c", mockScript},
		Timeout:    5 * time.Second,
	}

	ops, err := eval.ListOperations(context.Background(), PreflightContext{Allowed: []string{}})
	if err != nil {
		t.Fatalf("ListOperations: %v", err)
	}
	if len(ops) != 1 || ops[0].Op != "info/bam" {
		t.Fatalf("unexpected ops: %+v", ops)
	}

	_, err = eval.PrepareSubmission(context.Background(), PrepareRequest{
		Op:      "bad/path",
		Params:  map[string]any{},
		Context: PreflightContext{Allowed: []string{}},
	})
	assertRequestError(t, err, http.StatusForbidden, "path_not_allowed")

	est, err := eval.Estimate(context.Background(), EstimateRequest{
		Op:      "info/bam",
		Params:  map[string]any{"network": "off"},
		Context: PreflightContext{Allowed: []string{}},
	})
	if err != nil {
		t.Fatalf("Estimate: %v", err)
	}
	if !est.Ready {
		t.Fatalf("expected ready=true, got %+v", est)
	}

	lookupRes, err := eval.RunLookup(context.Background(), "read_manifest", map[string]any{"path": "/safe/a.manifest.json"}, PreflightContext{Allowed: []string{}})
	if err != nil {
		t.Fatalf("RunLookup: %v", err)
	}
	if document, ok := lookupRes.(LookupDocument); !ok || document["status"] != "ok" {
		t.Fatalf("unexpected lookup result: %+v", lookupRes)
	}
}

func TestPythonPreflightEvaluatorRealPlanHelperModule(t *testing.T) {
	pyExec := findRepoPython(t)
	if pyExec == "" {
		t.Skip("repo Python environment unavailable; skipping real plan_helper check")
	}

	eval := &PythonPreflightEvaluator{
		Executable: pyExec,
		Timeout:    15 * time.Second,
	}
	t.Cleanup(eval.Close)
	pctx := PreflightContext{Allowed: []string{}}

	ops, err := eval.ListOperations(context.Background(), pctx)
	if err != nil {
		t.Fatalf("ListOperations via plan_helper: %v", err)
	}
	if len(ops) == 0 {
		t.Fatal("expected non-empty operations list from plan_helper")
	}

	desc, err := eval.DescribeOperation(context.Background(), "tools/list", pctx)
	if err != nil {
		t.Fatalf("DescribeOperation via plan_helper: %v", err)
	}
	if desc.Op != "tools/list" {
		t.Fatalf("unexpected DescribeOperation result: %+v", desc)
	}

	lookups, err := eval.ListLookups(context.Background(), pctx)
	if err != nil {
		t.Fatalf("ListLookups via plan_helper: %v", err)
	}
	if len(lookups) < 3 {
		t.Fatalf("expected at least 3 lookups, got %d", len(lookups))
	}

	// Fail-closed non-nil empty Allowed MUST refuse lookup paths with 403 path_not_allowed.
	outside := filepath.Join(t.TempDir(), "sample.manifest.json")
	_, err = eval.RunLookup(context.Background(), "read_manifest", map[string]any{"path": outside}, pctx)
	assertRequestError(t, err, http.StatusForbidden, "path_not_allowed")

	// Capabilities and working copies actions via real plan_helper.
	caps, err := eval.Capabilities(context.Background(), pctx)
	if err != nil {
		t.Fatalf("Capabilities via plan_helper: %v", err)
	}
	if caps == nil {
		t.Fatalf("expected capabilities from plan_helper")
	}
	capsJSON, err := json.Marshal(caps)
	if err != nil {
		t.Fatalf("marshal capabilities: %v", err)
	}
	var capsFields map[string]json.RawMessage
	if err := json.Unmarshal(capsJSON, &capsFields); err != nil {
		t.Fatalf("decode capabilities: %v", err)
	}
	if _, ok := capsFields["logical_cpus"]; !ok {
		t.Fatalf("expected logical_cpus in capabilities: %s", capsJSON)
	}
	wc, err := eval.ListWorkingCopies(context.Background(), pctx)
	if err != nil {
		t.Fatalf("ListWorkingCopies via plan_helper: %v", err)
	}
	wcJSON, err := json.Marshal(wc)
	if err != nil {
		t.Fatal(err)
	}
	var wcFields map[string]json.RawMessage
	if err := json.Unmarshal(wcJSON, &wcFields); err != nil {
		t.Fatal(err)
	}
	if _, ok := wcFields["copies"]; !ok {
		t.Fatalf("expected copies in ListWorkingCopies: %s", wcJSON)
	}
}

func TestPythonBridgeEnvPrependsExplicitPythonBinAndScrubsGFC(t *testing.T) {
	binDir := t.TempDir()
	pyExe := filepath.Join(binDir, "python")

	env := pythonBridgeEnv([]string{
		"GFC_API_TOKEN=secret",
		"gfc_upstream_token=secret2",
		"KEEP=1",
		"PATH=/usr/bin",
	}, pyExe)

	var gotPath string
	var gotKeep bool
	for _, kv := range env {
		if strings.HasPrefix(strings.ToUpper(kv), "GFC_") {
			t.Fatalf("expected GFC_* env scrubbed, found %q", kv)
		}
		if kv == "KEEP=1" {
			gotKeep = true
		}
		if k, v, ok := strings.Cut(kv, "="); ok && strings.EqualFold(k, "PATH") {
			gotPath = v
		}
	}
	if !gotKeep {
		t.Fatal("expected KEEP=1 preserved")
	}
	parts := filepath.SplitList(gotPath)
	if len(parts) < 2 || filepath.Clean(parts[0]) != filepath.Clean(binDir) {
		t.Fatalf("expected %q prepended to PATH, got %q", binDir, gotPath)
	}

	// Already present on PATH must not be duplicated.
	sep := string(os.PathListSeparator)
	envDup := pythonBridgeEnv([]string{"PATH=" + binDir + sep + "/usr/bin"}, pyExe)
	for _, kv := range envDup {
		if k, v, ok := strings.Cut(kv, "="); ok && strings.EqualFold(k, "PATH") {
			if len(filepath.SplitList(v)) != 2 {
				t.Fatalf("expected no duplicate PATH entry, got %q", v)
			}
		}
	}

	// Already present later in PATH must be promoted to index 0 without duplication.
	envLater := pythonBridgeEnv([]string{"PATH=/usr/bin" + sep + binDir + sep + "/bin"}, pyExe)
	for _, kv := range envLater {
		if k, v, ok := strings.Cut(kv, "="); ok && strings.EqualFold(k, "PATH") {
			laterParts := filepath.SplitList(v)
			if len(laterParts) != 3 || filepath.Clean(laterParts[0]) != filepath.Clean(binDir) || laterParts[1] != "/usr/bin" || laterParts[2] != "/bin" {
				t.Fatalf("expected %q promoted to front without duplication, got %q", binDir, v)
			}
		}
	}

	// Non-promoted empty PATH components (POSIX current-dir entries) must be preserved.
	envEmptySeg := pythonBridgeEnv([]string{"PATH=/a" + sep + sep + binDir}, pyExe)
	wantEmptySeg := binDir + sep + "/a" + sep
	for _, kv := range envEmptySeg {
		if k, v, ok := strings.Cut(kv, "="); ok && strings.EqualFold(k, "PATH") {
			if v != wantEmptySeg {
				t.Fatalf("expected empty PATH component preserved (%q), got %q", wantEmptySeg, v)
			}
		}
	}

	// Bare executable name ("python3") must NOT prepend "." to PATH.
	envBare := pythonBridgeEnv([]string{"PATH=/usr/bin"}, "python3")
	for _, kv := range envBare {
		if k, v, ok := strings.Cut(kv, "="); ok && strings.EqualFold(k, "PATH") {
			if v != "/usr/bin" {
				t.Fatalf("bare executable mutated PATH to %q", v)
			}
		}
	}
}

func TestPythonBridgeEnvResolvesRelativeExecutableAndSkipsSeparatorDirs(t *testing.T) {
	launchDir := t.TempDir()
	binDir := filepath.Join(launchDir, "venv", "bin")
	if err := os.MkdirAll(binDir, 0o755); err != nil {
		t.Fatal(err)
	}
	relPy := filepath.Join("venv", "bin", "python")
	env := pythonBridgeEnvWithDir([]string{"PATH=/usr/bin"}, relPy, launchDir)
	var gotPath string
	for _, kv := range env {
		if k, v, ok := strings.Cut(kv, "="); ok && strings.EqualFold(k, "PATH") {
			gotPath = v
		}
	}
	parts := filepath.SplitList(gotPath)
	if len(parts) < 2 || !filepath.IsAbs(parts[0]) || filepath.Clean(parts[0]) != filepath.Clean(binDir) {
		t.Fatalf("expected absolute %q prepended to PATH, got %q", binDir, gotPath)
	}

	// Candidate directory containing the platform PATH list separator must be skipped
	// so it can never split into multiple PATH search entries.
	sep := string(os.PathListSeparator)
	sepDir := filepath.Join(launchDir, "env"+sep+"evil", "bin")
	if err := os.MkdirAll(sepDir, 0o755); err == nil {
		envSep := pythonBridgeEnvWithDir([]string{"PATH=/usr/bin"}, filepath.Join(sepDir, "python"), launchDir)
		for _, kv := range envSep {
			if k, v, ok := strings.Cut(kv, "="); ok && strings.EqualFold(k, "PATH") {
				if v != "/usr/bin" {
					t.Fatalf("expected separator-bearing dir to be skipped, got PATH=%q", v)
				}
			}
		}
	}
}

func TestLimitPreflightEvaluatorPreservesServerQueryEvaluator(t *testing.T) {
	eval := LimitPreflightEvaluator(&PythonPreflightEvaluator{}, 2)
	if _, ok := eval.(LookupEvaluator); !ok {
		t.Fatal("expected LimitPreflightEvaluator to preserve LookupEvaluator")
	}
	if _, ok := eval.(ServerQueryEvaluator); !ok {
		t.Fatal("expected LimitPreflightEvaluator to preserve ServerQueryEvaluator")
	}
}

func TestReadsConvertFastqBareOutputNamesAllowedAndEscapesRejected(t *testing.T) {
	allowedRoot := t.TempDir()
	outsideRoot := t.TempDir()
	inBAM := filepath.Join(allowedRoot, "sample.bam")
	outDir := filepath.Join(allowedRoot, "out")

	// Bare mate filenames (r1/r2/se) resolve inside outdir and are admitted.
	validSub := &PreparedSubmission{
		Op:     "reads/convert",
		Outdir: outDir,
		Params: map[string]any{
			"to":     "fastq",
			"input":  inBAM,
			"outdir": outDir,
			"r1":     "mate1.fq.gz",
			"r2":     "mate2.fq.gz",
			"se":     "unpaired.fq.gz",
		},
	}
	if err := validateSubmissionPathsAllowed(validSub, []string{allowedRoot}, ""); err != nil {
		t.Fatalf("expected bare FASTQ output names under allowed outdir to pass, got: %v", err)
	}

	// Absolute output path outside allowed roots must be rejected (403 path_not_allowed),
	// even if the file were catalogued as a read input.
	outsideSub := &PreparedSubmission{
		Op:     "reads/convert",
		Outdir: outDir,
		Params: map[string]any{
			"to":     "fastq",
			"input":  inBAM,
			"outdir": outDir,
			"r1":     filepath.Join(outsideRoot, "escape.fq.gz"),
		},
	}
	assertRequestError(t, validateSubmissionPathsAllowed(outsideSub, []string{allowedRoot}, ""), http.StatusForbidden, "path_not_allowed")

	// Home-relative (~) and drive-relative output names must be rejected (400 usage).
	for _, bad := range []string{"~/escape.fq.gz", "D:evil.fq.gz", ".."} {
		badSub := &PreparedSubmission{
			Op:     "reads/convert",
			Outdir: outDir,
			Params: map[string]any{
				"to":     "fastq",
				"input":  inBAM,
				"outdir": outDir,
				"r1":     bad,
			},
		}
		assertRequestError(t, validateSubmissionPathsAllowed(badSub, []string{allowedRoot}, ""), http.StatusBadRequest, "usage")
	}

	// uBAM mode keeps r1 as an input path, so a bare filename is rejected (400 usage).
	bareUbam := &PreparedSubmission{
		Op:     "reads/convert",
		Outdir: outDir,
		Params: map[string]any{
			"to":     "ubam",
			"outdir": outDir,
			"r1":     "mate1.fq.gz",
		},
	}
	assertRequestError(t, validateSubmissionPathsAllowed(bareUbam, []string{allowedRoot}, ""), http.StatusBadRequest, "usage")
}

func assertRequestError(t *testing.T, err error, wantStatus int, wantCode string) {
	t.Helper()
	var reqErr *RequestError
	if !errors.As(err, &reqErr) {
		t.Fatalf("expected *RequestError(%d, %s), got %T (%v)", wantStatus, wantCode, err, err)
	}
	if reqErr.Status != wantStatus || reqErr.Code != wantCode {
		t.Fatalf("got RequestError(%d, %q, %q), want (%d, %q)", reqErr.Status, reqErr.Code, reqErr.Message, wantStatus, wantCode)
	}
}

func TestOneShotPreflightRejectsSuccessfulJSONWithFailedExit(t *testing.T) {
	py, script := writeFakeStaticPreflightScript(t, "import sys\nprint('{\"ok\":true,\"data\":{}}', flush=True)\nsys.exit(3)\n")
	eval := &PythonPreflightEvaluator{Executable: py, Args: []string{script}, Timeout: 10 * time.Second}
	defer eval.Close()
	_, err := eval.invoke(context.Background(), preflightBridgeRequest{})
	if err == nil {
		t.Fatal("successful JSON hid failed helper exit")
	}
}
