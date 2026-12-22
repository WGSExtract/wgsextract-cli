package server

import (
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestFolderScanDiagnostic(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX link fixture")
	}
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(base, "real")
	link := filepath.Join(base, "link")
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	if !writeFolderScanDiagnostic(rec, &jobs.RequestError{Status: 403, Code: "path_not_allowed", AdmittedFolder: &jobs.AdmittedFolderFailure{Path: link, Reason: "link"}}) {
		t.Fatal("refusal was not explained")
	}
	var got struct {
		Error      struct{ Code, Message string }
		Diagnostic struct {
			SuggestedFolder string `json:"suggested_folder"`
		} `json:"folder_diagnostic"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if rec.Code != 403 || got.Error.Code != "path_not_allowed" || got.Diagnostic.SuggestedFolder != target || !strings.Contains(got.Error.Message, "Choose the real folder") {
		t.Fatalf("unexpected response %s", rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "admitted_folder") {
		t.Fatal("internal provenance leaked")
	}
	untouched := httptest.NewRecorder()
	if writeFolderScanDiagnostic(untouched, &jobs.RequestError{Status: 409, Code: "library_changed"}) {
		t.Fatal("unrelated error replaced")
	}
}

func TestUnadmittedFolderRefusalsDoNotInspectPaths(t *testing.T) {
	for _, code := range []string{"path_not_allowed", "not_found", "usage"} {
		rec := httptest.NewRecorder()
		cause := &jobs.RequestError{Status: 403, Code: code, Message: "original scope advice"}
		if writeFolderScanDiagnosticWithHint(rec, cause, func(string) (string, string) { t.Fatal("unadmitted refusal touched filesystem"); return "", "" }) {
			t.Fatal("changed unadmitted refusal")
		}
		if rec.Body.Len() != 0 {
			t.Fatal("wrote a replacement response")
		}
	}
}

func TestScanRejectsClientAdmissionMarker(t *testing.T) {
	_, client, base, _, _, _, _ := setupNativeLibraryHTTPServer(t, false)
	response, body := doJSON(t, client, "POST", base+"/v1/library/scan", map[string]any{"path": "/outside", "admitted_folder": map[string]string{"path": "/outside", "reason": "link"}}, map[string]string{"x-gfc-token": testDesktopToken})
	if response.StatusCode != 400 {
		t.Fatalf("accepted client marker: %d %v", response.StatusCode, body)
	}
	if _, ok := body["folder_diagnostic"]; ok {
		t.Fatal("client marker produced a diagnostic")
	}
}

func TestAdmissionMarkerCannotBeSerializedAsHTTPError(t *testing.T) {
	refusal := &jobs.RequestError{Status: 403, Code: "path_not_allowed", Message: "original", AdmittedFolder: &jobs.AdmittedFolderFailure{Path: "/private/internal-only", Reason: "link"}}
	for _, value := range []any{refusal, refusal.ToPayload()} {
		raw, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(raw), "internal-only") || strings.Contains(string(raw), "admitted_folder") {
			t.Fatalf("internal marker leaked: %s", raw)
		}
	}
}
