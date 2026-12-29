package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"sort"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func TestNativeIndexResponseContract(t *testing.T) {
	defs := loadServerResponsesSchemaDefs(t)
	for _, tc := range []struct {
		name  string
		path  string
		roots []string
	}{
		{name: "empty", path: "/v1", roots: nil},
		{name: "configured", path: "/v1/", roots: []string{"/b&c", "/a"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := Server{cfg: Config{NativeLibrary: &library.Service{}, CLIVersion: "test", APIToken: "token", PreflightAllowed: tc.roots}}
			req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080"+tc.path, nil)
			req.RemoteAddr = "127.0.0.1:12345"
			req.Header.Set("Authorization", "Bearer token")
			rec := httptest.NewRecorder()
			s.serveCLIOnlyHTTP(rec, req, 8080, false)

			legacy := map[string]any{
				"allowed_paths": append([]string{}, tc.roots...),
				"jobs":          "/v1/jobs",
				"lookups":       []string{"/v1/manifest", "/v1/variants", "/v1/report"},
				"name":          "wgsextract",
				"openapi":       "/v1/openapi.json",
				"ops":           "/v1/ops",
				"version":       "test",
			}
			checkNativeResponseBytes(t, defs, "Index", rec, http.StatusOK, legacy)
		})
	}
}

func TestNativeErrorResponseContract(t *testing.T) {
	defs := loadServerResponsesSchemaDefs(t)
	t.Run("plain", func(t *testing.T) {
		s := Server{cfg: Config{NativeLibrary: &library.Service{}}}
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8080/v1", nil)
		req.RemoteAddr = "127.0.0.1:12345"
		rec := httptest.NewRecorder()
		s.serveCLIOnlyHTTP(rec, req, 8080, false)
		legacy := map[string]any{"error": map[string]string{
			"code": "unauthorized", "message": "Send 'Authorization: Bearer <token>'.",
		}}
		checkNativeResponseBytes(t, defs, "Error", rec, http.StatusUnauthorized, legacy)
	})
	t.Run("folder diagnostic", func(t *testing.T) {
		rec := httptest.NewRecorder()
		if !writeFolderScanDiagnostic(rec, &jobs.RequestError{
			Status: http.StatusForbidden, Code: "path_not_allowed",
			AdmittedFolder: &jobs.AdmittedFolderFailure{Path: "/sample&folder", Reason: "missing"},
		}) {
			t.Fatal("folder diagnostic was not written")
		}
		legacy := map[string]any{
			"error":             map[string]string{"code": "path_not_allowed", "message": "This folder is missing. Check its location or reconnect the drive."},
			"folder_diagnostic": library.LibraryRootDiagnostic{Root: "/sample&folder", Reason: "missing"},
		}
		checkNativeResponseBytes(t, defs, "Error", rec, http.StatusForbidden, legacy)
	})
}

// legacyScanPlan is a full helper plan as the former map decoder saw it.
func legacyScanPlan(t *testing.T) map[string]any {
	t.Helper()
	var plan map[string]any
	if err := json.Unmarshal([]byte(`{
		"schema": "test", "scanned": ["/test&scan"], "layout": "auto", "origin_mode": "mixed", "depth": "deep",
		"limited": {"reason": "entries", "limit": 5000}, "skipped_links": 2,
		"entries": [{
			"key": "k", "kind": "genome", "name": "A&B", "sample_id": "S", "folder": "/a", "include": true,
			"lab_count": 1, "generated_count": 0, "existing": "e", "existing_person_id": "p",
			"files": [{"id": 0, "path": "/a/<1>.bam", "name": "<1>.bam", "role": "bam", "origin": "lab",
				"size": 4096, "folder": "", "include": false, "online_only": true}]
		}],
		"singlets": [{
			"key": "m", "kind": "microarray", "name": "M", "sample_id": "", "folder": "/a", "include": true,
			"lab_count": 0, "generated_count": 0, "files": []
		}]
	}`), &plan); err != nil {
		t.Fatal(err)
	}
	return plan
}

// retainedScanPlan is legacyScanPlan as the server keeps it, with fingerprints.
func retainedScanPlan(t *testing.T) *jobs.LibraryScanPlan {
	t.Helper()
	plan := legacyScanPlan(t)
	plan["fingerprints"] = map[string]string{"0": "not public"}
	return libraryScanPlan(t, plan)
}

func TestNativeDeepScanResponseContract(t *testing.T) {
	defs := loadServerResponsesSchemaDefs(t)
	id := strings.Repeat("a", 32)
	progress := map[string]any{"entries": 2, "files": 4, "folders": 1}
	counts := jobs.LibraryScanProgress{Entries: 2, Files: 4, Folders: 1}

	for _, tc := range []struct {
		name   string
		scan   *activeDeepScan
		legacy map[string]any
	}{
		{
			name: "running",
			scan: &activeDeepScan{id: id, state: "running"},
			legacy: map[string]any{
				"scan_id": id, "state": "running", "progress": map[string]any{"entries": 0, "files": 0, "folders": 0},
			},
		},
		{
			name: "done",
			scan: &activeDeepScan{id: id, state: "done", progress: counts, plan: retainedScanPlan(t)},
			legacy: map[string]any{
				"scan_id": id, "state": "done", "progress": progress, "plan": legacyScanPlan(t),
			},
		},
		{
			name: "failed",
			scan: &activeDeepScan{id: id, state: "failed", progress: counts,
				errPayload: &ErrorDetail{Code: "internal", Message: "The scan failed."}},
			legacy: map[string]any{
				"scan_id": id, "state": "failed", "progress": progress,
				"error": map[string]string{"code": "internal", "message": "The scan failed."},
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := httptest.NewRecorder()
			writeJSON(rec, http.StatusOK, tc.scan.viewLocked())
			checkNativeResponseBytes(t, defs, "LibraryDeepScan", rec, http.StatusOK, tc.legacy)
		})
	}
}

func TestNativeQuickScanResponseContract(t *testing.T) {
	defs := loadServerResponsesSchemaDefs(t)
	plan := retainedScanPlan(t)
	// Every plan field must be set, so a new one can't be left out of the reply.
	for i := range reflect.TypeFor[jobs.LibraryScanResult]().NumField() {
		if reflect.ValueOf(plan.LibraryScanResult).Field(i).IsZero() {
			t.Fatalf("legacyScanPlan doesn't set %s", reflect.TypeFor[jobs.LibraryScanResult]().Field(i).Name)
		}
	}
	store := newLibraryScanStore()
	quick, herr := store.RetainQuick(1, plan, jobs.LibraryScanProgress{Entries: 2, Files: 4, Folders: 1}, "version")
	if herr != nil {
		t.Fatal(herr)
	}
	rec := httptest.NewRecorder()
	writeJSON(rec, http.StatusOK, quick)
	legacy := legacyScanPlan(t)
	legacy["scan_id"] = quick.ScanID
	checkNativeResponseBytes(t, defs, "LibraryQuickScan", rec, http.StatusOK, legacy)

	cancelled, herr := store.Cancel(1, quick.ScanID)
	if herr != nil {
		t.Fatal(herr)
	}
	rec = httptest.NewRecorder()
	writeJSON(rec, http.StatusOK, cancelled)
	checkNativeResponseBytes(t, defs, "LibraryDeepScan", rec, http.StatusOK, map[string]any{
		"scan_id": quick.ScanID, "state": "cancelled", "progress": map[string]any{"entries": 2, "files": 4, "folders": 1},
	})
}

func TestNativeLibraryImportResponseContract(t *testing.T) {
	defs := loadServerResponsesSchemaDefs(t)
	version := strings.Repeat("a", 64)
	for _, tc := range []struct {
		name     string
		imported []jobs.LibraryImportItem
		legacy   []any
	}{
		{name: "empty", imported: []jobs.LibraryImportItem{}, legacy: []any{}},
		{
			name:     "items",
			imported: []jobs.LibraryImportItem{{ID: "person-id", Name: "A&B", Added: []string{"a", "b"}}},
			legacy: []any{map[string]any{
				"added": []string{"a", "b"}, "created": false, "id": "person-id", "name": "A&B",
			}},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := httptest.NewRecorder()
			writeJSON(rec, http.StatusOK, LibraryImportResult{Version: version, Imported: tc.imported})
			checkNativeResponseBytes(t, defs, "LibraryImportResult", rec, http.StatusOK,
				map[string]any{"version": version, "imported": tc.legacy})
		})
	}
}

// Remote sessions get the page without its host path.
func TestRemoteVariantPageBytes(t *testing.T) {
	cursor, disclaimer, empty := "12", "Research use only <&>", ""
	rows := []map[string]any{{"gene": "BRCA1", "pos": float64(100)}}
	for _, tc := range []struct {
		name string
		page jobs.VariantPage
		want string
	}{
		{"last page", jobs.VariantPage{Path: "/secret/a.tsv", Rows: []map[string]any{}}, `{"next_cursor":null,"rows":[]}`},
		{"full", jobs.VariantPage{Path: "/secret/a.tsv", Rows: rows, NextCursor: &cursor, Disclaimer: &disclaimer},
			`{"disclaimer":"Research use only \u003c\u0026\u003e","next_cursor":"12","rows":[{"gene":"BRCA1","pos":100}]}`},
		{"empty disclaimer", jobs.VariantPage{Path: "/secret/a.tsv", Rows: rows, Disclaimer: &empty},
			`{"disclaimer":"","next_cursor":null,"rows":[{"gene":"BRCA1","pos":100}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := json.Marshal(projectSavedArtifactForRemote(&tc.page))
			if err != nil || string(got) != tc.want {
				t.Fatalf("got %s, %v; want %s", got, err, tc.want)
			}
		})
	}
}

// The import request built from a retained scan must be unchanged by the typed plan.
func TestDecidedImportPlanBytes(t *testing.T) {
	got, herr := buildDecidedImportPlan(retainedScanPlan(t), []any{
		map[string]any{"key": "k", "person_id": "p", "lab": []any{json.Number("0")}},
		map[string]any{"key": "m", "name": "M"},
	})
	if herr != nil {
		t.Fatal(herr)
	}
	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	want := `{"entries":[{"files":[{"fingerprint":"not public","origin":"lab","path":"/a/\u003c1\u003e.bam"}],"merge_into_person_id":"p","name":"","sample_id":"S"}],` +
		`"schema":"wgsextract.mygenomes-plan/1","singlets":[{"files":[],"merge_into_person_id":"","name":"M","sample_id":""}]}`
	if string(raw) != want {
		t.Fatalf("got %s, want %s", raw, want)
	}
}

func checkLegacyResponseBytes(t *testing.T, rec *httptest.ResponseRecorder, status int, legacy any) {
	t.Helper()
	var want bytes.Buffer
	if err := json.NewEncoder(&want).Encode(legacy); err != nil {
		t.Fatal(err)
	}
	if rec.Code != status || !bytes.Equal(rec.Body.Bytes(), want.Bytes()) {
		t.Fatalf("got %d %q, want %d %q", rec.Code, rec.Body.String(), status, want.String())
	}
}

func checkNativeResponseBytes(t *testing.T, defs map[string]map[string]any, name string, rec *httptest.ResponseRecorder, status int, legacy any) {
	t.Helper()
	checkLegacyResponseBytes(t, rec, status, legacy)
	dec := json.NewDecoder(rec.Body)
	dec.UseNumber()
	var payload any
	if err := dec.Decode(&payload); err != nil {
		t.Fatal(err)
	}
	if err := validateAgainstSchemaDef(defs, name, payload); err != nil {
		t.Fatalf("%s: %v", name, err)
	}
}

func loadServerResponsesSchemaDefs(t *testing.T) map[string]map[string]any {
	t.Helper()
	schemaPath := filepath.Join("..", "..", "..", "src", "wgsextract_cli", "assets", "schemas", "wgsextract.server.responses.1.schema.json")
	raw, err := os.ReadFile(schemaPath)
	if err != nil {
		t.Fatalf("read server responses schema %s: %v", schemaPath, err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var doc map[string]any
	if err := dec.Decode(&doc); err != nil {
		t.Fatalf("decode server responses schema: %v", err)
	}
	rawDefs, ok := doc["$defs"].(map[string]any)
	if !ok || len(rawDefs) == 0 {
		t.Fatalf("schema missing $defs")
	}
	defs := make(map[string]map[string]any, len(rawDefs))
	for name, v := range rawDefs {
		m, ok := v.(map[string]any)
		if !ok {
			t.Fatalf("$defs[%q] is not an object", name)
		}
		defs[name] = m
	}
	return defs
}

func decodeJSONUseNumber(t *testing.T, v any) any {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("json.Marshal(%T): %v", v, err)
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.UseNumber()
	var out any
	if err := dec.Decode(&out); err != nil {
		t.Fatalf("json.Decode(%T): %v", v, err)
	}
	return out
}

func structJSONFields(typ reflect.Type) map[string]bool {
	for typ.Kind() == reflect.Ptr {
		typ = typ.Elem()
	}
	fields := make(map[string]bool)
	for i := 0; i < typ.NumField(); i++ {
		f := typ.Field(i)
		if !f.IsExported() {
			continue
		}
		tag := f.Tag.Get("json")
		if tag == "" {
			if f.Anonymous {
				for k := range structJSONFields(f.Type) {
					fields[k] = true
				}
			}
			continue
		}
		name := strings.Split(tag, ",")[0]
		if name == "-" || name == "" {
			continue
		}
		fields[name] = true
	}
	return fields
}

func validateAgainstSchemaDef(defs map[string]map[string]any, defName string, val any) error {
	schema, ok := defs[defName]
	if !ok {
		return fmt.Errorf("unknown schema definition %q", defName)
	}
	return validateValue(defs, schema, val, defName)
}

func validateValue(defs map[string]map[string]any, schema map[string]any, val any, path string) error {
	if ref, ok := schema["$ref"].(string); ok {
		const prefix = "#/$defs/"
		if !strings.HasPrefix(ref, prefix) {
			return fmt.Errorf("%s: unsupported $ref %q", path, ref)
		}
		target := strings.TrimPrefix(ref, prefix)
		targetSchema, exists := defs[target]
		if !exists {
			return fmt.Errorf("%s: unresolved $ref %q", path, ref)
		}
		return validateValue(defs, targetSchema, val, path)
	}

	if anyOf, ok := schema["anyOf"].([]any); ok {
		var errs []string
		for _, sub := range anyOf {
			subMap, ok := sub.(map[string]any)
			if !ok {
				continue
			}
			if err := validateValue(defs, subMap, val, path); err == nil {
				return nil
			} else {
				errs = append(errs, err.Error())
			}
		}
		return fmt.Errorf("%s: value %#v matched none of anyOf (%s)", path, val, strings.Join(errs, "; "))
	}

	if oneOf, ok := schema["oneOf"].([]any); ok {
		matched := 0
		var errs []string
		for _, sub := range oneOf {
			subMap, ok := sub.(map[string]any)
			if !ok {
				continue
			}
			if err := validateValue(defs, subMap, val, path); err == nil {
				matched++
			} else {
				errs = append(errs, err.Error())
			}
		}
		if matched != 1 {
			return fmt.Errorf("%s: expected 1 oneOf match, got %d (%s)", path, matched, strings.Join(errs, "; "))
		}
		return nil
	}

	if constVal, hasConst := schema["const"]; hasConst {
		if !jsonValuesEqual(val, constVal) {
			return fmt.Errorf("%s: got %#v, want const %#v", path, val, constVal)
		}
	}

	if enumVals, ok := schema["enum"].([]any); ok {
		found := false
		for _, allowed := range enumVals {
			if jsonValuesEqual(val, allowed) {
				found = true
				break
			}
		}
		if !found {
			return fmt.Errorf("%s: value %#v not in enum %v", path, val, enumVals)
		}
	}

	if typ, ok := schema["type"].(string); ok {
		if err := checkJSONType(typ, val, path); err != nil {
			return err
		}
	}

	switch v := val.(type) {
	case string:
		if minLen, ok := schemaNumber(schema["minLength"]); ok && len([]rune(v)) < int(minLen) {
			return fmt.Errorf("%s: string len %d < minLength %d", path, len([]rune(v)), int(minLen))
		}
		if maxLen, ok := schemaNumber(schema["maxLength"]); ok && len([]rune(v)) > int(maxLen) {
			return fmt.Errorf("%s: string len %d > maxLength %d", path, len([]rune(v)), int(maxLen))
		}
		if pat, ok := schema["pattern"].(string); ok {
			re, err := regexp.Compile(pat)
			if err != nil {
				return fmt.Errorf("%s: invalid regex %q: %v", path, pat, err)
			}
			if !re.MatchString(v) {
				return fmt.Errorf("%s: %q does not match pattern %q", path, v, pat)
			}
		}
	case json.Number:
		f, err := v.Float64()
		if err != nil {
			return fmt.Errorf("%s: invalid number %q: %v", path, v, err)
		}
		if minVal, ok := schemaNumber(schema["minimum"]); ok && f < minVal {
			return fmt.Errorf("%s: %v < minimum %v", path, f, minVal)
		}
		if maxVal, ok := schemaNumber(schema["maximum"]); ok && f > maxVal {
			return fmt.Errorf("%s: %v > maximum %v", path, f, maxVal)
		}
	case []any:
		if itemSchema, ok := schema["items"].(map[string]any); ok {
			for i, item := range v {
				if err := validateValue(defs, itemSchema, item, fmt.Sprintf("%s[%d]", path, i)); err != nil {
					return err
				}
			}
		}
	case map[string]any:
		props, _ := schema["properties"].(map[string]any)
		if reqList, ok := schema["required"].([]any); ok {
			for _, reqRaw := range reqList {
				reqKey, _ := reqRaw.(string)
				if _, present := v[reqKey]; !present {
					return fmt.Errorf("%s: missing required property %q", path, reqKey)
				}
			}
		}
		for k, propVal := range v {
			if propSchemaRaw, known := props[k]; known {
				propSchema, _ := propSchemaRaw.(map[string]any)
				if err := validateValue(defs, propSchema, propVal, path+"."+k); err != nil {
					return err
				}
				continue
			}
			addl, hasAddl := schema["additionalProperties"]
			if !hasAddl {
				// JSON Schema permits extra properties unless explicitly constrained.
				continue
			}
			switch ap := addl.(type) {
			case bool:
				if !ap {
					return fmt.Errorf("%s: additionalProperties=false forbids %q", path, k)
				}
			case map[string]any:
				if err := validateValue(defs, ap, propVal, path+"."+k); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

func checkJSONType(expected string, val any, path string) error {
	switch expected {
	case "null":
		if val != nil {
			return fmt.Errorf("%s: expected null, got %T", path, val)
		}
	case "boolean":
		if _, ok := val.(bool); !ok {
			return fmt.Errorf("%s: expected boolean, got %T", path, val)
		}
	case "string":
		if _, ok := val.(string); !ok {
			return fmt.Errorf("%s: expected string, got %T", path, val)
		}
	case "array":
		if _, ok := val.([]any); !ok {
			return fmt.Errorf("%s: expected array, got %T", path, val)
		}
	case "object":
		if _, ok := val.(map[string]any); !ok {
			return fmt.Errorf("%s: expected object, got %T", path, val)
		}
	case "number":
		if _, ok := val.(json.Number); !ok {
			return fmt.Errorf("%s: expected number, got %T", path, val)
		}
	case "integer":
		num, ok := val.(json.Number)
		if !ok {
			return fmt.Errorf("%s: expected integer, got %T", path, val)
		}
		if _, err := num.Int64(); err != nil {
			f, ferr := num.Float64()
			if ferr != nil || math.Trunc(f) != f {
				return fmt.Errorf("%s: expected integer, got %s", path, num)
			}
		}
	default:
		return fmt.Errorf("%s: unsupported schema type %q", path, expected)
	}
	return nil
}

func schemaNumber(raw any) (float64, bool) {
	switch n := raw.(type) {
	case json.Number:
		f, err := n.Float64()
		return f, err == nil
	case float64:
		return n, true
	case int:
		return float64(n), true
	default:
		return 0, false
	}
}

func jsonValuesEqual(a, b any) bool {
	na, oka := a.(json.Number)
	nb, okb := b.(json.Number)
	if oka && okb {
		fa, ea := na.Float64()
		fb, eb := nb.Float64()
		return ea == nil && eb == nil && fa == fb
	}
	return reflect.DeepEqual(a, b)
}

func TestGoResponseStructsMatchServerResponseSchema(t *testing.T) {
	diskAvailable, diskEstimated := float64(4096), float64(512)
	defs := loadServerResponsesSchemaDefs(t)

	f64 := func(v float64) *float64 { return &v }
	i64 := func(v int64) *int64 { return &v }
	intPtr := func(v int) *int { return &v }
	boolPtr := func(v bool) *bool { return &v }
	strPtr := func(v string) *string { return &v }

	const hex64 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	const hex64b = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	const hex64c = "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
	const hex64d = "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"

	jobsSex := jobs.SexEvidence{Value: "Female", Method: "chrX/chrY depth", Confidence: "high", Declared: false}
	jobsCovChrom := jobs.CoverageChromosome{Name: "chr1", Depth: f64(32.4), BreadthPct: f64(98.5)}
	jobsCovSum := jobs.CoverageSummary{
		JobID:         "11111111-1111-4111-8111-111111111111",
		Scope:         "whole_file",
		Region:        "chr1:1-1000",
		Sampled:       false,
		DepthMethod:   "read_counts",
		BreadthMethod: "exact",
		NGapsExcluded: boolPtr(true),
		MeanDepth:     f64(31.2),
		MappedPct:     f64(99.1),
		ReadLength:    f64(150.0),
		Paired:        boolPtr(true),
		SexEvidence:   &jobsSex,
		Chromosomes:   []jobs.CoverageChromosome{jobsCovChrom},
	}
	jobsCovOutcomeSex := jobs.CoverageOutcomeSexEvidence{
		Value: jobsSex.Value, Method: jobsSex.Method, Confidence: jobsSex.Confidence, Declared: jobsSex.Declared,
	}
	jobsCovOutcomeChrom := jobs.CoverageOutcomeChromosome{
		Name: jobsCovChrom.Name, Depth: jobsCovChrom.Depth, BreadthPct: jobsCovChrom.BreadthPct,
	}
	jobsCovOutcomeSum := jobs.CoverageOutcomeSummary{
		JobID: jobsCovSum.JobID, Scope: jobsCovSum.Scope, Region: &jobsCovSum.Region,
		Sampled: jobsCovSum.Sampled, DepthMethod: &jobsCovSum.DepthMethod, BreadthMethod: &jobsCovSum.BreadthMethod,
		NGapsExcluded: jobsCovSum.NGapsExcluded, MeanDepth: jobsCovSum.MeanDepth, MappedPct: jobsCovSum.MappedPct,
		ReadLength: jobsCovSum.ReadLength, Paired: jobsCovSum.Paired, SexEvidence: &jobsCovOutcomeSex,
		Chromosomes: []jobs.CoverageOutcomeChromosome{jobsCovOutcomeChrom},
	}
	jobsWC := jobs.WorkingCopyUsage{Bytes: 4096, IdleHours: 1.5}
	jobsProg := jobs.JobProgress{
		Stage:          "indexing",
		Message:        "Indexing BAM",
		Fraction:       f64(0.5),
		FractionScope:  "job",
		Step:           "index",
		StepStatus:     "running",
		BytesDone:      i64(512),
		BytesTotal:     i64(1024),
		BytesPerSecond: f64(256.0),
		EtaS:           f64(2.0),
		WorkingCopy:    &jobsWC,
	}
	jobsRepair := jobs.RepairHint{
		Op:              "reads/index",
		Path:            "/genomes/alice.bam",
		Params:          map[string]any{"input": "/genomes/alice.bam"},
		RequiresConsent: true,
	}
	jobsErr := jobs.JobError{
		Kind:     "input_error",
		Message:  "Missing index",
		Code:     strPtr("missing_index"),
		RepairOp: "reads/index",
		Repair:   &jobsRepair,
	}
	jobsFail := jobs.FailureAdvice{Reason: "missing_tool", Tools: []string{"samtools"}}
	jobsInv := jobs.JobInvocation{Argv: []string{"wgsextract", "inspect"}, Shell: "posix", Command: "wgsextract inspect"}
	jobsOrig := jobs.JobOrigin{Surface: "library", People: []string{"Alice"}, Position: intPtr(1), Total: intPtr(2)}
	jobsQ := jobs.JobQueue{Position: 1, Reason: "analysis_slot", BlockingJob: "22222222-2222-4222-8222-222222222222"}
	jobsIn := jobs.JobInputs{Paths: []string{"/genomes/alice.bam"}, SampleSelected: true}
	jobsRefDl := jobs.ReferenceDownload{Code: "hs38", Library: "/refs"}

	libSex := library.LibrarySex{Value: "Male", Method: "chrX/chrY depth", Confidence: "high", Declared: true}
	libCovChrom := library.CoverageChromosome{Name: "chr1", Depth: f64(30.1), BreadthPct: f64(97.2)}
	libCovSum := library.CoverageSummary{
		JobID:         "11111111-1111-4111-8111-111111111111",
		Scope:         "whole_file",
		Sampled:       false,
		NGapsExcluded: boolPtr(true),
		MeanDepth:     f64(30.1),
		MappedPct:     f64(99.0),
		ReadLength:    f64(150.0),
		Paired:        boolPtr(true),
		SexEvidence:   &libSex,
		Chromosomes:   []library.CoverageChromosome{libCovChrom},
	}
	libSel := library.LibrarySelection{Root: hex64, Path: "Alice/alice.bam", FileVersion: hex64b}
	libReadiness := library.LibraryReadiness{
		Index:                  "present",
		IndexBlocker:           "blocked",
		VariantProblem:         "problem",
		VariantCheckPending:    true,
		PlainVCF:               true,
		QuickCompress:          true,
		QuickSort:              true,
		FastqUncompressed:      true,
		CoordinateSorted:       boolPtr(true),
		Repairs:                []any{map[string]any{"op": "reads/index", "path": "alice.bam", "params": map[string]any{"input": "alice.bam"}}},
		PossibleSources:        []string{"alice.bam"},
		CatalogReference:       func() *string { v := "missing"; return &v }(),
		ReferenceDownloadBytes: i64(0),
	}
	libAvatar := library.LibraryAvatar{
		Path:      "/genomes/Alice/person_photo.jpg",
		Mtime:     1700000000,
		MediaType: "image/jpeg",
		ETag:      "etag-1",
		Removable: true,
	}
	libFile := library.LibraryFile{
		ID:                    hex64,
		Name:                  "alice.bam",
		Kind:                  library.KindBAM,
		SizeBytes:             1024,
		Status:                library.StatusReady,
		Generation:            "gen-1",
		Build:                 "hg38",
		Ref:                   "hs38",
		Depth:                 f64(30.1),
		DepthEstimated:        true,
		Coverage:              &libCovSum,
		Sex:                   "Male",
		SexEvidence:           &libSex,
		ObservedSex:           &libSex,
		YSexEvidence:          &libSex,
		SexPending:            boolPtr(false),
		SexRefreshing:         boolPtr(true),
		PersonSourcesComplete: boolPtr(false),
		ActiveJob:             func() *string { v := "active-job"; return &v }(),
		Caller:                "deepvariant",
		Kit:                   "23andMe",
		Location:              "/genomes/Alice/alice.bam",
		Folder:                "Alice",
		Readiness:             &libReadiness,
		Selection:             &libSel,
		CompressedCopyID:      hex64b,
		Job:                   "11111111-1111-4111-8111-111111111111",
		SourceIDs:             []string{hex64c},
		ResultIDs:             []string{hex64d},
		SourcesComplete:       true,
		Origin:                library.OriginLab,
		Primary:               true,
	}
	libPerson := library.LibraryPerson{
		ID:                "person-1",
		Name:              "Alice",
		Files:             []library.LibraryFile{libFile},
		Note:              "notes",
		Relationship:      "self",
		FirstTested:       "2024",
		Folder:            "Alice",
		Location:          "/genomes/Alice",
		Avatar:            &libAvatar,
		SexEvidence:       &libSex,
		CatalogUnreadable: false,
	}

	type structContractCase struct {
		name              string
		defName           string
		full              any
		minimal           any
		allowedSchemaOnly []string // optional schema fields populated outside this Go struct (e.g. Python enrichment)
	}

	scanPlan := retainedScanPlan(t)
	structCases := []structContractCase{
		// server package response DTOs, including generated envelopes
		{name: "server.Health", defName: "Health", full: Health{OK: true, Version: "1.0.0"}, minimal: Health{}},
		{
			name:    "server.Index",
			defName: "Index",
			full:    Index{Name: "wgsextract", Version: "1.0.0", Ops: "/v1/ops", Jobs: "/v1/jobs", OpenAPI: "/v1/openapi.json", Lookups: []string{"/v1/manifest"}, AllowedPaths: []string{"/allowed"}},
			minimal: Index{Lookups: []string{}, AllowedPaths: []string{}},
		},
		{
			name:    "server.ErrorDetail",
			defName: "ErrorDetail",
			full:    ErrorDetail{Code: "not_found", Message: "Not found."},
			minimal: ErrorDetail{},
		},
		{
			name:    "server.Error",
			defName: "Error",
			full: Error{
				Error:            ErrorDetail{Code: "online_only", Message: "Offline"},
				OnlineOnly:       &jobs.OnlineOnlyDisclosure{Files: []string{"a.bam"}, References: []string{}, Digest: hex64},
				FolderDiagnostic: &library.LibraryRootDiagnostic{Root: "/folder", Reason: "missing"},
			},
			minimal: Error{Error: ErrorDetail{Code: "not_found", Message: "Not found."}},
		},
		{
			name:    "server.Jobs",
			defName: "Jobs",
			full:    Jobs{Jobs: []jobs.JobSummary{{ID: "j1", Op: "file/info", Status: jobs.StatusQueued, Created: "2026-01-01T00:00:00Z"}}},
			minimal: Jobs{Jobs: []jobs.JobSummary{}},
		},
		{
			name:    "server.DetailedJobs",
			defName: "DetailedJobs",
			full:    DetailedJobs{Jobs: []jobs.JobDetail{{ID: "j1", Op: "file/info", Kind: jobs.KindQuery, Status: jobs.StatusQueued, Created: "2026-01-01T00:00:00Z"}}},
			minimal: DetailedJobs{Jobs: []jobs.JobDetail{}},
		},
		{
			name:    "server.Operations",
			defName: "Operations",
			full:    Operations{Ops: []jobs.OperationSummary{{Op: "file/info", Kind: jobs.KindQuery, Summary: "Inspect", Certification: "Certified"}}},
			minimal: Operations{Ops: []jobs.OperationSummary{}},
		},
		{name: "server.JobHistoryRemoved", defName: "JobHistoryRemoved", full: JobHistoryRemoved{Removed: []string{"j1"}}, minimal: JobHistoryRemoved{Removed: []string{}}},
		{
			name:    "server.LibrarySuggestionEvidence",
			defName: "LibrarySuggestionEvidence",
			full:    LibrarySuggestionEvidence{PersonID: "p1", Confidence: "strong_similarity", SharedSites: 100, Chromosomes: 22, Relatedness: 0.5, OpposingGenotypes: 1},
			minimal: LibrarySuggestionEvidence{Confidence: "strong_similarity"},
		},
		{
			name:    "server.LibrarySuggestion",
			defName: "LibrarySuggestion",
			full:    LibrarySuggestion{Status: "insufficient_data", Reason: strPtr("panel_unavailable"), Compared: 1, Matches: []LibrarySuggestionEvidence{{PersonID: "p1", Confidence: "strong_similarity", SharedSites: 100, Chromosomes: 22, Relatedness: 0.5, OpposingGenotypes: 1}}, Incomplete: true},
			minimal: LibrarySuggestion{Status: "no_match", Matches: []LibrarySuggestionEvidence{}},
		},

		// jobs package response DTOs
		{name: "jobs.CoverageChromosome", defName: "CoverageChromosome", full: jobsCovChrom, minimal: jobs.CoverageChromosome{Name: "chr1"}},
		{name: "jobs.CoverageSummary", defName: "CoverageSummary", full: jobsCovSum, minimal: jobs.CoverageSummary{JobID: "j1", Scope: "whole_file", Chromosomes: []jobs.CoverageChromosome{}}},
		{name: "jobs.CoverageBandRow", defName: "CoverageBandRow", full: jobs.CoverageBandRow{Name: "chr1", Fractions: []float64{0.1, 0.2, 0.3, 0.4}}, minimal: jobs.CoverageBandRow{Name: "", Fractions: []float64{}}},
		{name: "jobs.CoverageBands", defName: "CoverageBands", full: jobs.CoverageBands{NGapsExcluded: true, Rows: []jobs.CoverageBandRow{{Name: "chr1", Fractions: []float64{1}}}}, minimal: jobs.CoverageBands{Rows: []jobs.CoverageBandRow{}}},
		{name: "jobs.CoverageOutcomeSummary", defName: "CoverageSummary", full: jobsCovOutcomeSum, minimal: jobs.CoverageOutcomeSummary{Scope: "targets", Chromosomes: []jobs.CoverageOutcomeChromosome{}}},
		{name: "jobs.CoverageOutcomeChromosome", defName: "CoverageChromosome", full: jobsCovOutcomeChrom, minimal: jobs.CoverageOutcomeChromosome{Name: "chr1"}},
		{name: "jobs.CoverageOutcomeSexEvidence", defName: "LibrarySex", full: jobsCovOutcomeSex, minimal: jobs.CoverageOutcomeSexEvidence{Confidence: "low"}},
		{name: "jobs.CoverageOutcome", defName: "CoverageOutcome", full: jobs.CoverageOutcome{Summary: &jobsCovOutcomeSum, Bands: &jobs.CoverageBands{Rows: []jobs.CoverageBandRow{{Name: "chr1", Fractions: []float64{1}}}}, BandsUnavailable: boolPtr(false)}, minimal: jobs.CoverageOutcome{Summary: &jobs.CoverageOutcomeSummary{Scope: "targets", Chromosomes: []jobs.CoverageOutcomeChromosome{}}}},
		{name: "jobs.FailureAdvice", defName: "FailureAdvice", full: jobsFail, minimal: jobs.FailureAdvice{Reason: "missing_tool"}},
		{
			name:    "jobs.JobView",
			defName: "Job",
			full: jobs.JobView{
				ID: "j1", Op: "file/info", Kind: jobs.KindQuery, Status: jobs.StatusSucceeded,
				Created: "2026-01-01T00:00:00Z", Lane: "download", Started: "2026-01-01T00:00:01Z",
				Finished: "2026-01-01T00:00:02Z", ExitCode: intPtr(0), Error: &jobsErr,
				Progress: &jobsProg, WorkingCopy: &jobsWC, Result: map[string]any{"ok": true},
				CancelRequested: "2026-01-01T00:00:01Z", Params: map[string]any{"input": "a.bam"},
				RecipeSelector: "bam", YSexOverride: true, RerunOf: "j0", Invocation: &jobsInv,
				Inputs: &jobsIn, BatchMember: true, Queue: &jobsQ, Origin: &jobsOrig,
				Failure: &jobsFail, ReviewDownload: true, Destructive: false,
			},
			minimal: jobs.JobView{ID: "j1", Op: "file/info", Kind: jobs.KindQuery, Status: jobs.StatusQueued, Created: "2026-01-01T00:00:00Z"},
		},
		{
			name:    "jobs.JobDetail",
			defName: "JobDetail",
			full: jobs.JobDetail{
				ID: "j1", Op: "file/info", Kind: jobs.KindQuery, Status: jobs.StatusSucceeded,
				Created: "2026-01-01T00:00:00Z", SupportsStepResume: true, OutputCount: 1, WarningCount: 0,
				Lane: "download", Started: "2026-01-01T00:00:01Z", Finished: "2026-01-01T00:00:02Z",
				CancelRequested: "2026-01-01T00:00:01Z", Progress: &jobsProg, Error: &jobsErr,
				RerunOf: "j0", ReferenceDownload: &jobsRefDl, Inputs: &jobsIn, BatchMember: true,
				Queue: &jobsQ, Origin: &jobsOrig, Failure: &jobsFail, ReviewDownload: true,
				Destructive: false, AnalysisKey: "k1", RecipeSelector: "bam",
			},
			minimal: jobs.JobDetail{ID: "j1", Op: "file/info", Kind: jobs.KindQuery, Status: jobs.StatusQueued, Created: "2026-01-01T00:00:00Z"},
		},
		{name: "jobs.Capabilities", defName: "Capabilities", full: jobs.Capabilities{Architecture: strPtr("arm64"), Gpu: strPtr("NVIDIA"), LogicalCpus: f64(8), MemoryBytes: f64(17179869184)}, minimal: jobs.Capabilities{}},
		{name: "jobs.JobError", defName: "JobError", full: jobsErr, minimal: jobs.JobError{Kind: "err", Message: "failed"}},
		{
			name:    "jobs.JobEvent",
			defName: "JobEvent",
			full: jobs.JobEvent{
				Seq: 1, Type: "progress", Time: "2026-01-01T00:00:00Z", Status: jobs.StatusRunning,
				Stage: "index", Message: "running", Fraction: f64(0.25), FractionScope: "job",
				Step: "s1", StepStatus: "running", BytesDone: i64(10), BytesTotal: i64(40),
				BytesPerSecond: f64(5), EtaS: f64(6), WorkingCopy: &jobsWC,
			},
			minimal: jobs.JobEvent{Seq: 1, Type: "status", Time: "2026-01-01T00:00:00Z"},
		},
		{name: "jobs.JobHistoryUsage", defName: "JobHistoryUsage", full: jobs.JobHistoryUsage{Jobs: 10, Bytes: 2048, MinJobs: 5, MaxBytes: 1048576}, minimal: jobs.JobHistoryUsage{}},
		{name: "jobs.JobInputs", defName: "JobInputs", full: jobsIn, minimal: jobs.JobInputs{Paths: []string{}}},
		{name: "jobs.JobInvocation", defName: "JobInvocation", full: jobsInv, minimal: jobs.JobInvocation{Argv: []string{}, Shell: "posix", Command: ""}},
		{name: "jobs.JobOrigin", defName: "JobOrigin", full: jobsOrig, minimal: jobs.JobOrigin{Surface: "library"}},
		{name: "jobs.JobProgress", defName: "JobProgress", full: jobsProg, minimal: jobs.JobProgress{}},
		{name: "jobs.JobQueue", defName: "JobQueue", full: jobsQ, minimal: jobs.JobQueue{Position: 0, Reason: "analysis_slot"}},
		{
			name:    "jobs.JobSummary",
			defName: "JobSummary",
			full:    jobs.JobSummary{ID: "j1", Op: "file/info", Status: jobs.StatusSucceeded, Created: "2026-01-01T00:00:00Z", Finished: "2026-01-01T00:00:01Z", Lane: "download"},
			minimal: jobs.JobSummary{ID: "j1", Op: "file/info", Status: jobs.StatusQueued, Created: "2026-01-01T00:00:00Z"},
		},
		{
			name:    "jobs.OnlineOnlyDisclosure",
			defName: "OnlineOnlyDisclosure",
			full:    jobs.OnlineOnlyDisclosure{Files: []string{"a.bam"}, References: []string{"hs38"}, Digest: hex64},
			minimal: jobs.OnlineOnlyDisclosure{Files: []string{}, References: []string{}, Digest: hex64},
		},
		{
			name:    "jobs.OperationSummary",
			defName: "OperationSummary",
			full:    jobs.OperationSummary{Op: "file/info", Kind: jobs.KindQuery, Summary: "Inspect file", Certification: "Certified", Destructive: false},
			minimal: jobs.OperationSummary{Op: "file/info", Kind: jobs.KindQuery, Summary: "Inspect file", Certification: "Certified"},
		},
		{
			name:    "jobs.OperationDescription",
			defName: "OperationDescription",
			full:    jobs.OperationDescription{Op: "inspect", Kind: jobs.KindQuery, Summary: "Inspect", Certification: "Certified", Command: "inspect", Params: map[string]any{"type": "object"}, Destructive: func() *bool { v := false; return &v }(), DestructiveAllowed: func() *bool { v := true; return &v }()},
			minimal: jobs.OperationDescription{Kind: jobs.KindJob, Certification: "Experimental", Params: map[string]any{}},
		},
		{name: "jobs.ReferenceDownload", defName: "ReferenceDownload", full: jobsRefDl, minimal: jobsRefDl},
		{name: "jobs.RepairHint", defName: "RepairHint", full: jobsRepair, minimal: jobs.RepairHint{Op: "reads/index", Path: "a.bam", Params: map[string]any{}}},
		{name: "jobs.WorkingCopyView", defName: "WorkingCopyView", full: jobs.WorkingCopyView{ID: "copy", Source: "sample.cram", Bytes: 4096, LastUsed: 1.25, InUse: true}, minimal: jobs.WorkingCopyView{}},
		{name: "jobs.PublicDownloadTarget", defName: "PublicDownloadTarget", full: jobs.PublicDownloadTarget{Kind: "resource", ID: "x", Label: "X", Options: &map[string]any{"flag": false, "build": "hg38"}}, minimal: jobs.PublicDownloadTarget{Kind: "analysis"}},
		{name: "jobs.Diagnostic", defName: "Diagnostic", full: jobs.Diagnostic{Code: "missing", Field: "input", Severity: "error", Message: "Missing", Download: &jobs.PublicDownloadTarget{Kind: "reference"}, Environment: strPtr(""), Path: strPtr("a"), Tool: strPtr("tool"), RepairOp: strPtr("ref/get"), Repair: map[string]any{"op": "ref/get", "path": "a", "params": map[string]any{}, "future": true}}, minimal: jobs.Diagnostic{Severity: "warning"}},
		{name: "jobs.Estimate", defName: "Estimate", full: jobs.Estimate{Ready: true, Params: map[string]any{"future": []any{nil}}, WorkingCopyMode: "auto", Diagnostics: []jobs.Diagnostic{{Severity: "warning"}}, Steps: []string{"step"}, Uncertainty: []string{}, Unknown: []string{"disk"}, Disk: &[]jobs.DiskEstimate{}, MemoryBytes: f64(1), TempBytes: f64(0), OutputBytes: f64(1), DownloadBytes: f64(0), Threads: f64(1), WallTimeClass: strPtr("under_hour"), OnlineOnlyDigest: strPtr(hex64), OnlineOnlyReferences: &[]string{"ref"}, RemovalTargets: &[]string{"x.bai"}, RetainsCombinedKit: boolPtr(false)}, minimal: jobs.Estimate{Params: map[string]any{}, Diagnostics: []jobs.Diagnostic{}, Steps: []string{}, Uncertainty: []string{}, Unknown: []string{}}},
		{name: "jobs.DownloadRerun", defName: "DownloadRerun", full: jobs.DownloadRerun{Kind: "public-download", Plan: hex64, Files: []string{"a"}, Folders: []string{"b"}, Origins: []string{"o"}, DownloadBytes: f64(0), Licences: &[]string{"L"}}, minimal: jobs.DownloadRerun{Kind: "public-download", Files: []string{}, Folders: []string{}, Origins: []string{}}},
		{name: "jobs.OfflineRerun", defName: "OfflineRerun", full: jobs.OfflineRerun{Kind: "offline"}, minimal: jobs.OfflineRerun{Kind: "offline"}},
		{name: "jobs.DiskEstimate", defName: "DiskEstimate", full: jobs.DiskEstimate{AvailableBytes: &diskAvailable, Components: map[string]float64{"output": 512, "future": 0}, EstimatedBytes: &diskEstimated, Paths: []string{"sample"}}, minimal: jobs.DiskEstimate{Components: map[string]float64{}, Paths: []string{}}},
		{name: "jobs.LibraryScanFile", defName: "LibraryScanFile", full: scanPlan.Entries[0].Files[0], minimal: jobs.LibraryScanFile{Origin: "generated"}},
		{name: "jobs.LibraryScanProposal", defName: "LibraryScanProposal", full: scanPlan.Entries[0], minimal: jobs.LibraryScanProposal{Kind: "genome", Files: []jobs.LibraryScanFile{}}},
		{name: "jobs.LibraryScanLimited", defName: "LibraryScanLimited", full: *scanPlan.Limited, minimal: jobs.LibraryScanLimited{Reason: "depth"}},
		{name: "jobs.LibraryScanResult", defName: "LibraryScanResult", full: scanPlan.LibraryScanResult, minimal: jobs.LibraryScanResult{Scanned: []string{}, Layout: "auto", OriginMode: "auto", Depth: "quick", Entries: []jobs.LibraryScanProposal{}, Singlets: []jobs.LibraryScanProposal{}}},
		{name: "jobs.LibraryScanProgress", defName: "LibraryScanProgress", full: jobs.LibraryScanProgress{Entries: 2, Files: 4, Folders: 1}, minimal: jobs.LibraryScanProgress{}},
		{name: "jobs.LibraryImportItem", defName: "LibraryImportItem", full: jobs.LibraryImportItem{ID: "p1", Name: "A", Created: true, Added: []string{"/a"}}, minimal: jobs.LibraryImportItem{Added: []string{}}},
		{name: "server.LibraryQuickScan", defName: "LibraryQuickScan", full: *quickScanResponse(strings.Repeat("a", 32), scanPlan), minimal: LibraryQuickScan{ScanID: strings.Repeat("a", 32), Scanned: []string{}, Layout: "auto", OriginMode: "auto", Depth: "quick", Entries: []jobs.LibraryScanProposal{}, Singlets: []jobs.LibraryScanProposal{}}},
		{name: "jobs.VariantPage", defName: "VariantPage", full: jobs.VariantPage{Path: "a.tsv", Rows: []map[string]any{{"pos": 100, "future": []any{nil}}}, NextCursor: strPtr("1"), Disclaimer: strPtr("Research use only")}, minimal: jobs.VariantPage{Rows: []map[string]any{}}},
		{name: "jobs.WorkingCopies", defName: "WorkingCopies", full: jobs.WorkingCopies{Mode: "auto", IdleHours: 1.5, MaxSizeGib: 2.5, Copies: []jobs.WorkingCopyView{{ID: "copy", Source: "sample.cram", Bytes: 4096, LastUsed: 1.25, InUse: true}}}, minimal: jobs.WorkingCopies{Copies: []jobs.WorkingCopyView{}}},
		{name: "jobs.WorkingCopyRemoved", defName: "WorkingCopyRemoved", full: jobs.WorkingCopyRemoved{Removed: true}, minimal: jobs.WorkingCopyRemoved{}},
		{name: "jobs.WorkingCopyUsage", defName: "WorkingCopyUsage", full: jobsWC, minimal: jobs.WorkingCopyUsage{}},
		{name: "jobs.SexEvidence", defName: "LibrarySex", full: jobsSex, minimal: jobsSex},

		// library package response DTOs
		{
			name:    "library.BrowseEntry",
			defName: "BrowseEntry",
			full:    library.BrowseEntry{Root: hex64, Path: "a.bam", Name: "a.bam", Kind: "BAM", SizeBytes: i64(1024), FileVersion: hex64b, OnlineOnly: false},
			minimal: library.BrowseEntry{Root: hex64, Path: "a.bam", Name: "a.bam", Kind: "BAM"},
		},
		{name: "library.CoverageChromosome", defName: "CoverageChromosome", full: libCovChrom, minimal: library.CoverageChromosome{Name: "chr1"}},
		{name: "library.CoverageSummary", defName: "CoverageSummary", full: libCovSum, minimal: library.CoverageSummary{JobID: "j1", Scope: "whole_file", Chromosomes: []library.CoverageChromosome{}}},
		{
			name:    "library.Library",
			defName: "Library",
			full:    library.Library{People: []library.LibraryPerson{libPerson}, Unassigned: []library.LibraryFile{libFile}, Unlisted: []library.LibraryFile{}, Truncated: false, Version: hex64},
			minimal: library.Library{People: []library.LibraryPerson{}, Unassigned: []library.LibraryFile{}, Unlisted: []library.LibraryFile{}, Version: hex64},
		},
		{name: "library.LibraryAvatar", defName: "LibraryAvatar", full: libAvatar, minimal: libAvatar},
		{name: "library.LibraryAvatarUpdate", defName: "LibraryAvatarUpdate", full: library.LibraryAvatarUpdate{Avatar: &libAvatar}, minimal: library.LibraryAvatarUpdate{Avatar: &library.LibraryAvatar{Path: "photo.jpg", MediaType: "image/jpeg", ETag: "etag-1"}}},
		{name: "library.LibraryAvatarRemoval", defName: "LibraryAvatarRemoval", full: library.LibraryAvatarRemoval{Removed: true, Avatar: &libAvatar}, minimal: library.LibraryAvatarRemoval{Avatar: nil}},
		{
			name:    "library.LibraryBrowse",
			defName: "LibraryBrowse",
			full:    library.LibraryBrowse{Entries: []library.BrowseEntry{{Root: hex64, Path: "a.bam", Name: "a.bam", Kind: "BAM"}}, Truncated: false},
			minimal: library.LibraryBrowse{Entries: []library.BrowseEntry{}},
		},
		{
			name:    "library.LibraryDisk",
			defName: "LibraryDisk",
			full:    library.LibraryDisk{ID: hex64, Name: "/genomes", FreeBytes: 1000, TotalBytes: 2000, ReservedBytes: i64(100), KnownReservedBytes: 100, UnestimatedJobs: 0},
			minimal: library.LibraryDisk{ID: hex64, Name: "/genomes", FreeBytes: 0, TotalBytes: 0, ReservedBytes: nil, KnownReservedBytes: 0, UnestimatedJobs: 0},
		},
		{
			name:    "library.LibraryDisks",
			defName: "LibraryDisks",
			full:    library.LibraryDisks{Disks: []library.LibraryDisk{{ID: hex64, Name: "/genomes", FreeBytes: 1000, TotalBytes: 2000, ReservedBytes: i64(0)}}},
			minimal: library.LibraryDisks{Disks: []library.LibraryDisk{}},
		},
		{
			name:    "library.LibraryFile",
			defName: "LibraryFile",
			full:    libFile,
			minimal: library.LibraryFile{ID: hex64, Name: "a.bam", Kind: library.KindBAM, SizeBytes: 10, Status: library.StatusReady},
		},
		{name: "library.LibraryFileMoved", defName: "LibraryFileMoved", full: library.LibraryFileMoved{Version: hex64, PersonID: "p1"}, minimal: library.LibraryFileMoved{Version: hex64, PersonID: "p1"}},
		{name: "library.LibraryPerson", defName: "LibraryPerson", full: libPerson, minimal: library.LibraryPerson{ID: "p1", Name: "Alice", Files: []library.LibraryFile{}}},
		{name: "library.LibraryPersonCreated", defName: "LibraryPersonCreated", full: library.LibraryPersonCreated{Version: hex64, PersonID: "p1"}, minimal: library.LibraryPersonCreated{Version: hex64, PersonID: "p1"}},
		{name: "library.LibraryPersonRemoved", defName: "LibraryPersonRemoved", full: library.LibraryPersonRemoved{Version: hex64, Deleted: []string{hex64b}}, minimal: library.LibraryPersonRemoved{Version: hex64}},
		{
			name:    "library.LibraryReadiness",
			defName: "LibraryReadiness",
			full:    libReadiness,
			minimal: library.LibraryReadiness{},
		},
		{name: "library.LibraryRegistration", defName: "LibraryRegistration", full: library.LibraryRegistration{PersonID: "p1", FileID: hex64, Version: hex64b}, minimal: library.LibraryRegistration{PersonID: "p1", FileID: hex64}},
		{
			name:    "library.LibraryRemovableFile",
			defName: "LibraryRemovableFile",
			full:    library.LibraryRemovableFile{ID: hex64, Name: "a.bam", Path: "/g/a.bam", SizeBytes: 100, Indexes: []string{"/g/a.bam.bai"}},
			minimal: library.LibraryRemovableFile{ID: hex64, Name: "a.bam", Path: "/g/a.bam", SizeBytes: 0, Indexes: []string{}},
		},
		{
			name:    "library.LibraryRemovableOutputs",
			defName: "LibraryRemovableOutputs",
			full:    library.LibraryRemovableOutputs{Version: hex64, DestructiveAllowed: true, Files: []library.LibraryRemovableFile{{ID: hex64b, Name: "a.bam", Path: "/g/a.bam", SizeBytes: 100, Indexes: []string{}}}},
			minimal: library.LibraryRemovableOutputs{Version: hex64, DestructiveAllowed: false, Files: []library.LibraryRemovableFile{}},
		},
		{name: "library.LibraryRevision", defName: "LibraryMutationResult", full: library.LibraryRevision{Version: hex64}, minimal: library.LibraryRevision{Version: hex64}},
		{name: "library.LibrarySelection", defName: "LibrarySelection", full: libSel, minimal: libSel},
		{name: "library.LibrarySex", defName: "LibrarySex", full: libSex, minimal: libSex},
	}

	for _, tc := range structCases {
		t.Run(tc.name, func(t *testing.T) {
			def, ok := defs[tc.defName]
			if !ok {
				t.Fatalf("schema $defs missing %q", tc.defName)
			}
			propsRaw, _ := def["properties"].(map[string]any)
			reqSet := map[string]bool{}
			if reqList, ok := def["required"].([]any); ok {
				for _, r := range reqList {
					if s, ok := r.(string); ok {
						reqSet[s] = true
					}
				}
			}
			allowedOnly := map[string]bool{}
			for _, k := range tc.allowedSchemaOnly {
				allowedOnly[k] = true
			}

			// Check A: exact Go struct JSON tag <-> schema property parity.
			goFields := structJSONFields(reflect.TypeOf(tc.full))
			var goOnly, schemaOnly []string
			for k := range goFields {
				if _, exists := propsRaw[k]; !exists {
					goOnly = append(goOnly, k)
				}
			}
			for k := range propsRaw {
				if !goFields[k] {
					if reqSet[k] {
						t.Errorf("%s: Go struct is missing REQUIRED schema property %q", tc.name, k)
					}
					if !allowedOnly[k] {
						schemaOnly = append(schemaOnly, k)
					}
				}
			}
			for k := range allowedOnly {
				if _, inSchema := propsRaw[k]; !inSchema {
					t.Errorf("%s: allowedSchemaOnly entry %q no longer exists in schema %q", tc.name, k, tc.defName)
				}
				if goFields[k] {
					t.Errorf("%s: allowedSchemaOnly entry %q is now present on Go struct; remove from allowlist", tc.name, k)
				}
			}
			sort.Strings(goOnly)
			sort.Strings(schemaOnly)
			if len(goOnly) > 0 {
				t.Errorf("%s: Go struct has JSON fields absent from schema %q: %v", tc.name, tc.defName, goOnly)
			}
			if len(schemaOnly) > 0 {
				t.Errorf("%s: schema %q has undocumented properties absent from Go struct: %v", tc.name, tc.defName, schemaOnly)
			}

			// Check B: marshaled fixtures validate against the Draft 2020-12 schema definition.
			if err := validateAgainstSchemaDef(defs, tc.defName, decodeJSONUseNumber(t, tc.full)); err != nil {
				t.Errorf("%s full fixture failed schema %q: %v", tc.name, tc.defName, err)
			}
			if err := validateAgainstSchemaDef(defs, tc.defName, decodeJSONUseNumber(t, tc.minimal)); err != nil {
				t.Errorf("%s minimal fixture failed schema %q: %v", tc.name, tc.defName, err)
			}
		})
	}

	// Server-emitted envelope responses constructed as maps/structs in daemon/internal/server/.
	envelopeCases := []struct {
		defName string
		payload any
	}{
		{defName: "Health", payload: Health{OK: true, Version: "1.0.0"}},
		{defName: "Jobs", payload: Jobs{Jobs: []jobs.JobSummary{{ID: "j1", Op: "file/info", Status: jobs.StatusQueued, Created: "2026-01-01T00:00:00Z"}}}},
		{defName: "DetailedJobs", payload: DetailedJobs{Jobs: []jobs.JobDetail{{ID: "j1", Op: "file/info", Kind: jobs.KindQuery, Status: jobs.StatusQueued, Created: "2026-01-01T00:00:00Z"}}}},
		{defName: "Operations", payload: map[string]any{"ops": []jobs.OperationSummary{{Op: "file/info", Kind: jobs.KindQuery, Summary: "Inspect", Certification: "Certified"}}}},
		{defName: "JobHistoryRemoved", payload: JobHistoryRemoved{Removed: []string{"j1"}}},
		{defName: "LibraryAvatarUpdate", payload: library.LibraryAvatarUpdate{Avatar: &libAvatar}},
		{defName: "LibraryAvatarRemoval", payload: library.LibraryAvatarRemoval{Removed: true, Avatar: nil}},
		{defName: "WorkingCopyRemoved", payload: jobs.WorkingCopyRemoved{Removed: true}},
		{defName: "WorkingCopies", payload: jobs.WorkingCopies{Mode: "auto", IdleHours: 1.5, MaxSizeGib: 2.5, Copies: []jobs.WorkingCopyView{{ID: "copy", Source: "sample.cram", Bytes: 4096, LastUsed: 1.25, InUse: true}}}},
		{defName: "WorkingCopyView", payload: jobs.WorkingCopyView{}},
		{defName: "LibraryImportResult", payload: LibraryImportResult{Version: hex64, Imported: []jobs.LibraryImportItem{}, RefreshRequired: true}},
		{defName: "LibraryMutationResult", payload: library.LibraryRevision{Version: hex64, RefreshRequired: true}},
		{defName: "LibraryPersonCreated", payload: library.LibraryPersonCreated{Version: hex64, PersonID: hex64, RefreshRequired: true}},
		{defName: "LibraryPersonRemoved", payload: library.LibraryPersonRemoved{Version: hex64, Deleted: []string{"output.bam"}, RefreshRequired: true}},
		{defName: "LibraryFileMoved", payload: library.LibraryFileMoved{Version: hex64, PersonID: hex64, RefreshRequired: true}},
		{defName: "LibraryRegistration", payload: library.LibraryRegistration{PersonID: hex64, FileID: hex64b, RefreshRequired: true}},
	}
	for _, ec := range envelopeCases {
		t.Run("envelope."+ec.defName, func(t *testing.T) {
			if err := validateAgainstSchemaDef(defs, ec.defName, decodeJSONUseNumber(t, ec.payload)); err != nil {
				t.Fatalf("envelope %q failed schema validation: %v", ec.defName, err)
			}
		})
	}
}

func TestResponseSchemaValidatorCatchesDrift(t *testing.T) {
	defs := loadServerResponsesSchemaDefs(t)

	// Missing required field must fail.
	if err := validateAgainstSchemaDef(defs, "Health", decodeJSONUseNumber(t, map[string]any{"ok": true})); err == nil {
		t.Fatal("expected missing required field 'version' to fail validation")
	}
	// Wrong field type must fail.
	if err := validateAgainstSchemaDef(defs, "Health", decodeJSONUseNumber(t, map[string]any{"ok": "yes", "version": "1.0"})); err == nil {
		t.Fatal("expected string for boolean 'ok' to fail validation")
	}
	// Unknown extra fields must fail for an explicitly closed definition.
	if closed, ok := defs["LibraryReadiness"]["additionalProperties"].(bool); !ok || closed {
		t.Fatal("LibraryReadiness must explicitly set additionalProperties=false")
	}
	readiness := map[string]any{"index": "missing"}
	if err := validateAgainstSchemaDef(defs, "LibraryReadiness", decodeJSONUseNumber(t, readiness)); err != nil {
		t.Fatalf("valid LibraryReadiness fixture failed: %v", err)
	}
	readiness["extra_drift"] = 1
	if err := validateAgainstSchemaDef(defs, "LibraryReadiness", decodeJSONUseNumber(t, readiness)); err == nil || !strings.Contains(err.Error(), `additionalProperties=false forbids "extra_drift"`) {
		t.Fatalf("expected unexpected extra property to fail validation, got %v", err)
	}
	// Unknown extra field must fail.
	if err := validateAgainstSchemaDef(defs, "WorkingCopyRemoved", decodeJSONUseNumber(t, map[string]any{"removed": true, "extra_drift": 1})); err == nil {
		t.Fatal("expected unexpected extra property to fail validation")
	}
	// Invalid enum value must fail.
	if err := validateAgainstSchemaDef(defs, "LibraryFile", decodeJSONUseNumber(t, map[string]any{
		"id": "f1", "name": "a.bam", "kind": "NOT_A_REAL_KIND", "size_bytes": 10, "status": "ready",
	})); err == nil {
		t.Fatal("expected invalid LibraryFile.kind enum value to fail validation")
	}
}

func TestValidateValueAdditionalProperties(t *testing.T) {
	for _, tc := range []struct {
		name       string
		additional any
		value      any
		valid      bool
	}{
		{"omitted", nil, map[string]any{"nested": nil}, true},
		{"explicit_open", true, map[string]any{"nested": nil}, true},
		{"closed", false, "extra", false},
		{"typed_extra", map[string]any{"type": "string"}, "extra", true},
		{"wrong_extra_type", map[string]any{"type": "string"}, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			schema := map[string]any{"type": "object", "properties": map[string]any{"known": map[string]any{"type": "string"}}}
			if tc.additional != nil {
				schema["additionalProperties"] = tc.additional
			}
			value := decodeJSONUseNumber(t, map[string]any{"known": "value", "extra": tc.value})
			err := validateValue(nil, schema, value, "fixture")
			if (err == nil) != tc.valid {
				t.Fatalf("valid=%v, error=%v", tc.valid, err)
			}
		})
	}
}

func TestCoverageOutcomeValidatesClosedSummaryProperties(t *testing.T) {
	defs := loadServerResponsesSchemaDefs(t)
	summary := map[string]any{
		"job_id": "j", "scope": "whole_file", "sampled": false,
		"chromosomes":  []any{map[string]any{"name": "chr1", "depth": 0}},
		"sex_evidence": map[string]any{"value": "", "method": "", "confidence": "low", "declared": false},
		"region":       "",
	}
	outcome := map[string]any{"summary": summary}
	for _, name := range []string{"CoverageSummary", "CoverageOutcome"} {
		var value any = summary
		if name == "CoverageOutcome" {
			value = outcome
		}
		if err := validateAgainstSchemaDef(defs, name, decodeJSONUseNumber(t, value)); err != nil {
			t.Fatalf("valid %s rejected: %v", name, err)
		}
	}
	encoded, err := json.Marshal(outcome)
	if err != nil {
		t.Fatal(err)
	}
	var roundTrip jobs.CoverageOutcome
	if err := json.Unmarshal(encoded, &roundTrip); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(decodeJSONUseNumber(t, roundTrip.Summary), decodeJSONUseNumber(t, summary)) {
		t.Fatalf("summary metadata lost: %s", encoded)
	}
	for _, extraTarget := range []map[string]any{
		summary,
		summary["chromosomes"].([]any)[0].(map[string]any),
		summary["sex_evidence"].(map[string]any),
	} {
		extraTarget["extra"] = nil
		if err := validateAgainstSchemaDef(defs, "CoverageOutcome", decodeJSONUseNumber(t, outcome)); err == nil {
			t.Fatal("unknown core coverage property accepted")
		}
		delete(extraTarget, "extra")
	}
	summary["scope"] = "unknown"
	if err := validateAgainstSchemaDef(defs, "CoverageOutcome", decodeJSONUseNumber(t, outcome)); err == nil {
		t.Fatal("invalid known summary enum accepted")
	}
}

func TestResponseSchemaValidatorRespectsAdditionalProperties(t *testing.T) {
	defs := map[string]map[string]any{}
	for _, tc := range []struct {
		name       string
		additional any
		present    bool
		valid      bool
	}{
		{"omitted", nil, false, true}, {"true", true, true, true}, {"false", false, true, false},
		{"typed", map[string]any{"type": "string"}, true, true},
		{"wrong typed", map[string]any{"type": "boolean"}, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			schema := map[string]any{"type": "object", "properties": map[string]any{"known": map[string]any{"type": "boolean"}}, "required": []any{"known"}}
			if tc.present {
				schema["additionalProperties"] = tc.additional
			}
			err := validateValue(defs, schema, map[string]any{"known": true, "extra": "value"}, "test")
			if (err == nil) != tc.valid {
				t.Fatalf("err=%v valid=%v", err, tc.valid)
			}
			if err := validateValue(defs, schema, map[string]any{"known": "wrong"}, "test"); err == nil {
				t.Fatal("wrong known type accepted")
			}
		})
	}
}
