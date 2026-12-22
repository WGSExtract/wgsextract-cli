package server

import (
	"errors"
	"net/http"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

// Only the internal Python admission result can authorize diagnostic inspection.
// Client path text and generic scope errors are never sufficient. HTTP status and
// code stay unchanged; the internal marker is not forwarded to the client.
func writeFolderScanDiagnostic(w http.ResponseWriter, cause error) bool {
	return writeFolderScanDiagnosticWithHint(w, cause, confined.RootLinkHint)
}

func writeFolderScanDiagnosticWithHint(w http.ResponseWriter, cause error, hint func(string) (string, string)) bool {
	var refusal *jobs.RequestError
	if !errors.As(cause, &refusal) || refusal.AdmittedFolder == nil {
		return false
	}
	admitted := refusal.AdmittedFolder
	if admitted.Path == "" {
		return false
	}
	d := library.LibraryRootDiagnostic{Root: admitted.Path, Reason: admitted.Reason}
	message := ""
	switch d.Reason {
	case "link":
		_, d.SuggestedFolder = hint(admitted.Path)
		message = "This folder is a link. Choose the real folder instead."
		if d.SuggestedFolder != "" {
			message = "This folder is a link. Choose the real folder instead: " + d.SuggestedFolder
		}
	case "missing":
		message = "This folder is missing. Check its location or reconnect the drive."
	case "unreadable":
		message = "This folder cannot be read. Check its permissions and try again."
	default:
		return false
	}
	writeJSON(w, refusal.Status, map[string]any{"error": map[string]string{"code": refusal.Code, "message": message}, "folder_diagnostic": d})
	return true
}
