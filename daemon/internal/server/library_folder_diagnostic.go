package server

import (
	"errors"
	"net/http"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

// Explain only an existing scan refusal. This does not admit paths, resolve
// approved roots, or change the helper's no-follow decision. Scan is local-only.
func writeFolderScanDiagnostic(w http.ResponseWriter, path string, cause error) bool {
	var refusal *jobs.RequestError
	if !errors.As(cause, &refusal) || (refusal.Code != "path_not_allowed" && refusal.Code != "not_found") {
		return false
	}
	d := library.FolderDiagnostic(path)
	if d == nil {
		return false
	}
	message := "This folder cannot be read. Check its permissions and try again."
	switch d.Reason {
	case "link":
		message = "This folder is a link. Choose the real folder instead."
		if d.SuggestedFolder != "" {
			message = "This folder is a link. Choose the real folder instead: " + d.SuggestedFolder
		}
	case "missing":
		message = "This folder is missing. Check its location or reconnect the drive."
	}
	detail := map[string]string{"code": "folder_" + d.Reason, "message": message}
	if d.SuggestedFolder != "" {
		detail["path"] = d.SuggestedFolder
	}
	writeJSON(w, refusal.Status, map[string]any{"error": detail})
	return true
}
